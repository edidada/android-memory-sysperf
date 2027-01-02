"""派生指标过滤的布尔组合表达式（all / any / not 嵌套）自测（7.43；knowledge/04 第 4.28 节）。

7.41 / 7.42 的 `filter_grid` 只支持「单指标比较 + 全部 AND」。7.43 在只读过滤层 `memcg_global_filter`
加布尔节点 `MetricNot` / `MetricAll` / `MetricAny`、`normalize_filter`、`check_filter_expr`、`describe_filter`，
把 `filter_by_metrics` 升级为按表达式短路求值，六个 `filter_grid` 全部改走 `check_filter_expr` + `describe_filter`。

走查 FR ~ FW：
- FR 纯层：`MetricNot / MetricAll / MetricAny` 构造校验与 frozen、展平 / 双重取反 / 混合序列归一、
  `normalize_filter` 各写法与报错文案、`describe_filter` 格式与 `describe_where` 一致性、`filter_by_metrics`
  的 OR / NOT / 嵌套 / 短路调用序（合成 3 点）；
- FS 走查 D 2×2 `lmkd_whatif.WhatIfResult.filter_grid`：`kills [1, 0, 0, 0]`、`reclaimed_file_kb
  [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`——
  OR（`kills >= 1 或 reclaimed_file_kb >= 800` → P0 / P2 / P3）、NOT（`非(kills >= 1)` → P1 / P2 / P3）、
  双重取反、`all(any(...), not(...))`、`any(all(...), ...)` 全覆盖、空结果 / 未知指标短路 / 类型报错文案；
- FT 走查 O 6 点与走查 P 6 点 `memcg_whatif.MemcgWhatIfResult.filter_grid`：`group.bg.throttled_steps
  [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350,
  2 900, 3 200]` 与 `oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、
  `free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`；
- FU 走查 G 4 行 `cost_benefit.CostBenefitReport.filter_grid`：`peak_some [23.0, 26.0, 30.0, 33.0]`、
  `backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`、`compress_ms` 全 6.0——
  OR / NOT / `all(any(...), ...)`、非数值字段与非数值指标在嵌套里的报错、空结果 `非(...)` 文案；
- FV 走查 Q 12 行 `memcg_cost_benefit.MemcgCostBenefitReport.filter_grid`：`compress_ms` 行 7 = 4.5 / 行 11
  = 3.0、`free_floor_kb` 行 6/7 = 3350、行 10/11 = 3200、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100,
  1 100, 200, 200, 800, 800]`——OR / NOT / 嵌套、`high_kb` 轴元组收窄；
- FW `check_filter_expr` 直接校验、嵌套深度上限 `FILTER_MAX_DEPTH = 32`、`normalize_where` /
  `check_filter_where` 平铺契约不变、六个模块导出同一套节点类。
"""
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

import sysperf.cost_benefit as cost_benefit_mod
import sysperf.lmkd_whatif as lmkd_whatif_mod
import sysperf.memcg_cost_benefit as memcg_cost_benefit_mod
import sysperf.memcg_global_cost_benefit as memcg_global_cost_benefit_mod
import sysperf.memcg_global_filter as filter_mod
import sysperf.memcg_global_whatif as memcg_global_whatif_mod
import sysperf.memcg_whatif as memcg_whatif_mod
from sysperf.cost_benefit import CostBenefitReport, run_cost_benefit_scan
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfResult, run_grid
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from sysperf.memcg_cost_benefit import MemcgCostBenefitReport, run_memcg_cost_benefit_scan
from sysperf.memcg_global_filter import (
    FILTER_GRID_NO_CONDITIONS,
    FILTER_LOGIC_KEYS,
    FILTER_MAX_DEPTH,
    FILTER_OPS,
    MetricAll,
    MetricAny,
    MetricNot,
    MetricWhere,
    check_filter_expr,
    check_filter_where,
    describe_filter,
    describe_where,
    filter_by_metrics,
    normalize_filter,
    normalize_where,
)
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


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_whatif_filter_grid 同口径，走查 D / O / P / G / Q）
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


# ---------------------------------------------------------------------------
# FR：纯层（节点构造 / normalize_filter / describe_filter / filter_by_metrics）
# ---------------------------------------------------------------------------


def test_filter_expr_nodes_and_normalization():
    """走查 FR：布尔节点构造校验、归一化（展平 / 双重取反 / 混合序列）、格式化、filter_by_metrics 短路求值。"""
    leaf = MetricWhere("k", ">=", 1)
    leaf_n = MetricWhere("n", "<", 5)
    leaf_m = MetricWhere("m", "==", 0)

    # ---- 常量 ----
    assert FILTER_LOGIC_KEYS == ("all", "any", "not")
    assert FILTER_MAX_DEPTH == 32
    assert FILTER_OPS == ("==", "!=", "<", "<=", ">", ">=")

    # ---- MetricNot ----
    not_leaf = MetricNot(leaf)
    assert not_leaf.child is leaf
    assert MetricNot(("k", ">=", 1)) == not_leaf
    assert MetricNot({"metric": "k", "op": ">=", "value": 1}) == not_leaf
    with pytest.raises(FrozenInstanceError):
        not_leaf.child = leaf_n  # type: ignore[misc]
    # 构造期不消双重取反：两层仍是两层，归一化时才消去
    dbl = MetricNot(MetricNot(leaf))
    assert isinstance(dbl.child, MetricNot)
    assert dbl.child == not_leaf
    assert normalize_filter(dbl) == leaf
    assert normalize_filter(MetricNot(MetricNot(MetricNot(leaf)))) == not_leaf

    # ---- MetricAll / MetricAny ----
    all_ab = MetricAll((leaf, ("n", "<", 5)))
    assert all_ab.children == (leaf, leaf_n)
    assert MetricAny((leaf, leaf_n)).children == (leaf, leaf_n)
    # 同类型嵌套展平
    assert MetricAll((MetricAll((leaf, leaf_n)), leaf_m)) == MetricAll((leaf, leaf_n, leaf_m))
    assert MetricAny((MetricAny((leaf, leaf_n)), leaf_m)) == MetricAny((leaf, leaf_n, leaf_m))
    # 不跨类型展平
    assert MetricAll((MetricAny((leaf, leaf_n)), leaf_m)).children == (
        MetricAny((leaf, leaf_n)),
        leaf_m,
    )
    assert MetricAll((leaf,)).children == (leaf,)
    assert MetricAny((leaf,)).children == (leaf,)
    with pytest.raises(FrozenInstanceError):
        all_ab.children = (leaf,)  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        MetricAny((leaf,)).children = ()  # type: ignore[misc]

    # ---- normalize_filter：空条件 ----
    assert normalize_filter(None) is None
    assert normalize_filter([]) is None
    assert normalize_filter(()) is None
    assert normalize_filter(iter([])) is None
    assert normalize_filter(set()) is None

    # ---- normalize_filter：平铺写法（与 normalize_where 等价） ----
    assert normalize_filter(leaf) is leaf
    assert normalize_filter({"metric": "k", "op": ">=", "value": 1}) == leaf
    assert normalize_filter(("k", ">=", 1)) == leaf
    assert normalize_filter(["k", ">=", 1]) == leaf
    assert normalize_filter([leaf]) == leaf
    assert normalize_filter([("k", ">=", 1)]) == leaf
    assert normalize_filter([leaf, leaf_n]) == MetricAll((leaf, leaf_n))
    assert normalize_filter((leaf, leaf_n)) == MetricAll((leaf, leaf_n))
    assert normalize_filter([leaf, leaf_n, leaf_m]) == MetricAll((leaf, leaf_n, leaf_m))
    assert normalize_filter(x for x in [leaf, leaf_n]) == MetricAll((leaf, leaf_n))

    # ---- normalize_filter：布尔映射 ----
    assert normalize_filter({"all": [("k", ">=", 1), ("n", "<", 5)]}) == MetricAll((leaf, leaf_n))
    assert normalize_filter({"any": [("k", ">=", 1), ("n", "<", 5)]}) == MetricAny((leaf, leaf_n))
    assert normalize_filter({"not": ("k", ">=", 1)}) == not_leaf
    assert normalize_filter({"not": leaf}) == not_leaf
    assert normalize_filter({"all": [leaf]}) == MetricAll((leaf,))
    assert normalize_filter({"any": [leaf]}) == MetricAny((leaf,))
    assert normalize_filter({"all": [leaf, {"all": [leaf_n, leaf_m]}]}) == MetricAll(
        (leaf, leaf_n, leaf_m)
    )
    assert normalize_filter({"any": [leaf, {"any": [leaf_n, leaf_m]}]}) == MetricAny(
        (leaf, leaf_n, leaf_m)
    )

    # ---- 双重取反消去 ----
    assert normalize_filter({"not": {"not": leaf}}) == leaf
    assert normalize_filter({"not": {"not": ("k", ">=", 1)}}) == leaf
    assert normalize_filter({"not": {"not": {"not": leaf}}}) == not_leaf
    assert normalize_filter([{"not": {"not": leaf}}, leaf_n]) == MetricAll((leaf, leaf_n))

    # ---- 混合序列 = 隐式 AND ----
    assert normalize_filter([leaf, {"any": [leaf_n, leaf_m]}]) == MetricAll(
        (leaf, MetricAny((leaf_n, leaf_m)))
    )

    # ---- 幂等 ----
    expr = normalize_filter({"any": [{"all": [leaf, leaf_n]}, {"not": {"not": leaf_m}}]})
    assert expr == MetricAny((MetricAll((leaf, leaf_n)), leaf_m))
    assert normalize_filter(expr) == expr
    assert normalize_filter(normalize_filter(expr)) == expr

    # ---- 构造 / 归一报错文案 ----
    assert _val_err(lambda: MetricAll(())) == "逻辑条件 all 至少需要一个子条件"
    assert _val_err(lambda: MetricAny(())) == "逻辑条件 any 至少需要一个子条件"
    assert _val_err(lambda: MetricAll("abc")) == "逻辑条件 all 需要子条件序列，得到 'abc'"
    assert _val_err(lambda: MetricAny(5)) == "逻辑条件 any 需要子条件序列，得到 5"
    assert _val_err(lambda: MetricAll((None,))) == "逻辑条件 all 的子条件不能为空，得到 None"
    assert _val_err(lambda: MetricAny(([],))) == "逻辑条件 any 的子条件不能为空，得到 []"
    assert _val_err(lambda: MetricNot(None)) == "逻辑条件 not 需要一个子条件，得到 None"
    assert _val_err(lambda: MetricNot([])) == "逻辑条件 not 需要一个子条件，得到 []"
    assert _val_err(lambda: normalize_filter({"all": []})) == "逻辑条件 all 至少需要一个子条件"
    assert _val_err(lambda: normalize_filter({"any": []})) == "逻辑条件 any 至少需要一个子条件"
    assert _val_err(lambda: normalize_filter({"any": "abc"})) == "逻辑条件 any 需要子条件序列，得到 'abc'"
    assert _val_err(lambda: normalize_filter({"all": 5})) == "逻辑条件 all 需要子条件序列，得到 5"
    assert _val_err(lambda: normalize_filter({"not": None})) == "逻辑条件 not 需要一个子条件，得到 None"
    assert _val_err(lambda: normalize_filter({"any": [None]})) == "逻辑条件 any 的子条件不能为空，得到 None"
    assert _val_err(lambda: normalize_filter({"all": [leaf, []]})) == "逻辑条件 all 的子条件不能为空，得到 []"
    assert (
        _val_err(lambda: normalize_filter({"all": [leaf], "not": leaf}))
        == "逻辑条件映射需要且只包含 all / any / not 之一，得到 ['all', 'not']"
    )
    assert (
        _val_err(lambda: normalize_filter({"all": [leaf], "metric": "k"}))
        == "逻辑条件映射需要且只包含 all / any / not 之一，得到 ['all', 'metric']"
    )
    # 与 normalize_where 一致的平铺报错
    assert (
        _val_err(lambda: normalize_filter({"metric": "k", "op": ">="}))
        == "指标条件映射需要且只包含 metric / op / value 三个键，得到 ['metric', 'op']"
    )
    assert _val_err(lambda: normalize_filter(("k", ">="))) == "指标条件元组必须是 (metric, op, value) 三元组，得到 ('k', '>=')"
    assert _val_err(lambda: normalize_filter((1, ">=", 2))) == "指标条件元组必须是 (metric, op, value) 三元组，得到 (1, '>=', 2)"
    assert _val_err(lambda: normalize_filter([1])) == "指标条件元组必须是 (metric, op, value) 三元组，得到 [1]"
    assert (
        _val_err(lambda: normalize_filter("bogus"))
        == '指标条件 \'bogus\' 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    assert (
        _val_err(lambda: normalize_filter([leaf, 5]))
        == '指标条件 5 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )

    # ---- describe_filter ----
    assert describe_filter(None) == "（空）"
    assert describe_filter([]) == "（空）"
    assert describe_filter(leaf) == "k >= 1"
    assert describe_filter(MetricWhere("s", "==", "x")) == "s == 'x'"
    assert describe_filter(MetricWhere("first_kill_step", "==", None)) == "first_kill_step == None"
    assert describe_filter(MetricWhere("flag", "==", True)) == "flag == True"
    assert describe_filter(MetricAll((leaf, leaf_n))) == "k >= 1 且 n < 5"
    assert describe_filter(MetricAny((leaf, leaf_n))) == "k >= 1 或 n < 5"
    assert describe_filter(not_leaf) == "非(k >= 1)"
    assert describe_filter(MetricAll((leaf, MetricAny((leaf_n, leaf_m))))) == "k >= 1 且 (n < 5 或 m == 0)"
    assert describe_filter(MetricAny((MetricAll((leaf, leaf_n)), leaf_m))) == "(k >= 1 且 n < 5) 或 m == 0"
    assert describe_filter(MetricNot(MetricAll((leaf, leaf_n)))) == "非(k >= 1 且 n < 5)"
    assert describe_filter(MetricAll((leaf, not_leaf))) == "k >= 1 且 (非(k >= 1))"
    assert describe_filter({"any": [("k", ">=", 1), ("n", "<", 5)]}) == "k >= 1 或 n < 5"
    assert describe_filter({"not": {"not": ("k", ">=", 1)}}) == "k >= 1"
    # 平铺条件与 describe_where 逐字符一致
    assert describe_filter([leaf, leaf_n]) == describe_where((leaf, leaf_n)) == "k >= 1 且 n < 5"

    # ---- filter_by_metrics：合成 3 点上的短路求值 ----
    pts = [
        SimpleNamespace(params={"a": 1}, summary={"k": 3, "n": 2, "s": "x", "flag": True}),
        SimpleNamespace(params={"a": 2}, summary={"k": 0, "n": 5, "s": "y", "flag": False}),
        SimpleNamespace(params={"a": 3}, summary={"k": 1, "n": 0, "s": "z", "flag": True}),
    ]
    calls = []

    def getter(pt, name):
        calls.append((pt.params["a"], name))
        return pt.summary[name]

    # OR：P1 首个分支为真即短路；P2 需看第二分支
    kept = filter_by_metrics(pts, {"any": [("k", ">=", 1), ("n", ">=", 5)]}, metric_getter=getter)
    assert kept == (pts[0], pts[1], pts[2])
    assert kept[0] is pts[0] and kept[1] is pts[1] and kept[2] is pts[2]
    assert calls == [(1, "k"), (2, "k"), (2, "n"), (3, "k")]

    # AND：某条失败后不再求后续分支
    calls.clear()
    kept = filter_by_metrics(pts, [("k", ">=", 1), ("n", ">", 0)], metric_getter=getter)
    assert kept == (pts[0],)
    assert calls == [(1, "k"), (1, "n"), (2, "k"), (3, "k"), (3, "n")]

    # NOT
    calls.clear()
    kept = filter_by_metrics(pts, {"not": ("k", ">=", 1)}, metric_getter=getter)
    assert kept == (pts[1],)
    assert calls == [(1, "k"), (2, "k"), (3, "k")]

    # NOT(bool 指标)
    assert filter_by_metrics(pts, MetricNot(MetricWhere("flag", "==", False)), metric_getter=getter) == (
        pts[0],
        pts[2],
    )

    # 嵌套：all(any(...), not(...))，短路顺序逐条可查
    calls.clear()
    kept = filter_by_metrics(
        pts,
        {"all": [{"any": [("k", ">=", 1), ("n", ">=", 5)]}, {"not": ("s", "==", "z")}]},
        metric_getter=getter,
    )
    assert kept == (pts[0], pts[1])
    assert calls == [
        (1, "k"),
        (1, "s"),
        (2, "k"),
        (2, "n"),
        (2, "s"),
        (3, "k"),
        (3, "s"),
    ]

    # OR 第一分支已为真的点不会触发第二分支的未知指标：P1 通过，P2 触发 KeyError
    calls.clear()
    with pytest.raises(KeyError):
        filter_by_metrics(
            pts,
            {"any": [("k", ">=", 1), ("bogus", ">=", 0)]},
            metric_getter=getter,
        )
    assert calls == [(1, "k"), (2, "k"), (2, "bogus")]

    # 空条件：全部保留且不求值
    calls.clear()
    assert filter_by_metrics(pts, None, metric_getter=getter) == tuple(pts)
    assert filter_by_metrics(pts, [], metric_getter=getter) == tuple(pts)
    assert filter_by_metrics(pts, (), metric_getter=getter) == tuple(pts)
    assert filter_by_metrics(pts, set(), metric_getter=getter) == tuple(pts)
    assert calls == []

    # 生成器点集 / 空点集 / 嵌套里的类型不可比较
    assert filter_by_metrics(
        (p for p in pts),
        MetricAny((MetricWhere("n", ">=", 5), MetricWhere("k", "==", 3))),
        metric_getter=getter,
    ) == (pts[0], pts[1])
    assert filter_by_metrics([], MetricAny((leaf, leaf_n)), metric_getter=getter) == ()
    assert (
        _val_err(
            lambda: filter_by_metrics(
                pts, [("k", ">=", 1), ("k", ">=", "a")], metric_getter=getter
            )
        )
        == "指标 'k' 的取值 3 与阈值 'a' 无法比较（>=）"
    )


# ---------------------------------------------------------------------------
# FS：走查 D 2×2 网格上的布尔组合过滤
# ---------------------------------------------------------------------------


def test_filter_expr_on_walkthrough_d_lmkd():
    """走查 FS：走查 D 4 点网格 —— OR / NOT / 双重取反 / 嵌套 all·any·not、空结果文案、短路与类型报错。"""
    result = _walk_d_grid()
    assert len(result) == 4
    assert result.axis_names == (SOME, THRASH)
    assert result.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert result.values("kills") == [1, 0, 0, 0]
    assert result.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert result.values("backpressure_steps") == [0, 0, 2, 2]
    assert result.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = result.points

    # 1) OR：kills >= 1 或 reclaimed_file_kb >= 800 → P0 / P2 / P3
    any_sub = result.filter_grid({"any": [("kills", ">=", 1), ("reclaimed_file_kb", ">=", 800)]})
    assert isinstance(any_sub, WhatIfResult) and any_sub is not result
    assert tuple(id(p) for p in any_sub.points) == (id(p0), id(p2), id(p3))
    assert any_sub.axis_names == result.axis_names
    assert any_sub.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert any_sub.values("kills") == [1, 0, 0]
    assert any_sub.values("reclaimed_file_kb") == [600, 800, 800]
    assert any_sub.values("backpressure_steps") == [0, 2, 2]
    # 等价写法（节点 / 包一层 list / 孩子混写 MetricWhere 与三元组）逐点一致
    for variant in (
        MetricAny((MetricWhere("kills", ">=", 1), MetricWhere("reclaimed_file_kb", ">=", 800))),
        [{"any": [("kills", ">=", 1), ("reclaimed_file_kb", ">=", 800)]}],
        {"any": [MetricWhere("kills", ">=", 1), ("reclaimed_file_kb", ">=", 800)]},
    ):
        other = result.filter_grid(variant)
        assert other is not any_sub
        assert tuple(id(p) for p in other.points) == (id(p0), id(p2), id(p3))
        assert other.axis_values == any_sub.axis_values

    # 2) NOT：非(kills >= 1) → P1 / P2 / P3
    not_sub = result.filter_grid({"not": ("kills", ">=", 1)})
    assert isinstance(not_sub, WhatIfResult) and not_sub is not result
    assert tuple(id(p) for p in not_sub.points) == (id(p1), id(p2), id(p3))
    assert not_sub.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert not_sub.values("kills") == [0, 0, 0]
    assert not_sub.values("first_kill_step") == [None, None, None]
    assert tuple(
        id(p) for p in result.filter_grid(MetricNot(MetricWhere("kills", ">=", 1))).points
    ) == (id(p1), id(p2), id(p3))

    # 双重取反 = 原条件：只剩 P0，两轴都收窄成单值
    dbl = result.filter_grid({"not": {"not": ("kills", ">=", 1)}})
    assert tuple(id(p) for p in dbl.points) == (id(p0),)
    assert dbl.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert dbl.values("kills") == [1]
    plain = result.filter_grid(("kills", ">=", 1))
    assert tuple(id(p) for p in plain.points) == (id(p0),)
    assert plain.axis_values == dbl.axis_values

    # 3) 嵌套 all(any(...), not(...))：any 留 P0 / P2 / P3，not(backpressure_steps >= 2) 只留 steps == 0 的 P0
    nested = result.filter_grid(
        {
            "all": [
                {"any": [("kills", ">=", 1), ("reclaimed_file_kb", ">=", 800)]},
                {"not": ("backpressure_steps", ">=", 2)},
            ]
        }
    )
    assert tuple(id(p) for p in nested.points) == (id(p0),)
    assert nested.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert nested.values("kills") == [1]
    assert nested.values("first_kill_step") == [2]

    # 4) 嵌套 any(all(...), ...)：all 分支只命中 P0，第二分支 first_kill_step == None 命中 P1 / P2 / P3 → 全 4 点
    all_sub = result.filter_grid(
        {
            "any": [
                {"all": [("kills", ">=", 1), ("backpressure_steps", "==", 0)]},
                ("first_kill_step", "==", None),
            ]
        }
    )
    assert tuple(id(p) for p in all_sub.points) == (id(p0), id(p1), id(p2), id(p3))
    assert all_sub.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert all_sub.values("kills") == [1, 0, 0, 0]

    # 5) 空结果文案：describe_filter 格式化（OR / 嵌套 NOT 加圆括号）
    assert (
        _val_err(
            lambda: result.filter_grid(
                {"any": [("kills", ">=", 5), ("backpressure_steps", ">=", 9)]}
            )
        )
        == "按指标条件 kills >= 5 或 backpressure_steps >= 9 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: result.filter_grid(
                {"all": [("kills", ">=", 1), {"not": ("backpressure_steps", "==", 0)}]}
            )
        )
        == "按指标条件 kills >= 1 且 (非(backpressure_steps == 0)) 过滤后没有任何点（当前网格共 4 个点）"
    )

    # 6) 短路：P0 命中第一分支不求值未知指标；P1 进入第二分支才报未知指标
    assert (
        _val_err(
            lambda: result.filter_grid(
                {"any": [("kills", ">=", 1), ("no_such_metric", ">=", 0)]}
            )
        )
        == "未知指标 'no_such_metric'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    # 嵌套里的叶子错误原样透传
    assert (
        _val_err(lambda: result.filter_grid({"not": ("kills", ">=", "a")}))
        == "指标 'kills' 的取值 1 与阈值 'a' 无法比较（>=）"
    )
    # 空 where 仍是统一文案
    assert _val_err(lambda: result.filter_grid({"any": []})) == "逻辑条件 any 至少需要一个子条件"
    assert _val_err(lambda: result.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 7) 原网格不被修改
    assert len(result) == 4
    assert result.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert result.values("kills") == [1, 0, 0, 0]


# ---------------------------------------------------------------------------
# FT：走查 O / P 6 点网格（memcg_whatif）
# ---------------------------------------------------------------------------


def test_filter_expr_on_walkthrough_o_and_p_memcg():
    """走查 FT：走查 O 6 点（throttled_steps / swapped_kb / free_kb）与走查 P 6 点（oom_kills_total / first_oom_kill_step）。"""
    # ---- 走查 O ----
    o = _walk_o_grid()
    assert len(o) == 6
    assert o.axis_names == (BG_HIGH, ZRAM)
    assert o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = o.points

    # OR：throttled_steps >= 2（P2 / P4）或 swapped_kb >= 600（P3 / P5）→ P2 / P3 / P4 / P5
    or_sub = o.filter_grid(
        {"any": [("group.bg.throttled_steps", ">=", 2), ("group.bg.swapped_kb", ">=", 600)]}
    )
    assert isinstance(or_sub, MemcgWhatIfResult) and or_sub is not o
    assert tuple(id(p) for p in or_sub.points) == (id(o2), id(o3), id(o4), id(o5))
    assert or_sub.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert or_sub.values("group.bg.throttled_steps") == [3, 1, 2, 0]
    assert or_sub.values("group.bg.swapped_kb") == [0, 900, 0, 600]

    # NOT：非(throttled_steps == 0) → P2 / P3 / P4
    not_sub = o.filter_grid({"not": ("group.bg.throttled_steps", "==", 0)})
    assert tuple(id(p) for p in not_sub.points) == (id(o2), id(o3), id(o4))
    assert not_sub.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert not_sub.values("free_kb") == [2_900, 3_350, 2_900]

    # 嵌套 any(all(throttled >= 1, swapped == 0), throttled == 0)：
    # all 分支命中 P2 / P4，throttled == 0 命中 P0 / P1 / P5 → P0 / P1 / P2 / P4 / P5
    nested = o.filter_grid(
        {
            "any": [
                {"all": [("group.bg.throttled_steps", ">=", 1), ("group.bg.swapped_kb", "==", 0)]},
                ("group.bg.throttled_steps", "==", 0),
            ]
        }
    )
    assert tuple(id(p) for p in nested.points) == (id(o0), id(o1), id(o2), id(o4), id(o5))
    assert nested.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert nested.values("group.bg.throttled_steps") == [0, 0, 3, 2, 0]

    # all(not(throttled == 0), free_kb >= 2900) → P2 / P3 / P4（三者 free_kb 均 >= 2900）
    not_all = o.filter_grid(
        {"all": [{"not": ("group.bg.throttled_steps", "==", 0)}, ("free_kb", ">=", 2_900)]}
    )
    assert tuple(id(p) for p in not_all.points) == (id(o2), id(o3), id(o4))
    assert not_all.values("free_kb") == [2_900, 3_350, 2_900]

    # 空结果：throttled >= 4 无点，describe 保留嵌套 NOT 的圆括号
    assert (
        _val_err(
            lambda: o.filter_grid(
                {
                    "all": [
                        ("group.bg.throttled_steps", ">=", 4),
                        {"not": ("group.bg.swapped_kb", ">=", 0)},
                    ]
                }
            )
        )
        == "按指标条件 group.bg.throttled_steps >= 4 且 (非(group.bg.swapped_kb >= 0)) 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert len(o) == 6
    assert o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}

    # ---- 走查 P ----
    p = _walk_p_grid()
    assert len(p) == 6
    assert p.axis_names == (APP_MAX, CR)
    assert p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = p.points

    # NOT + None：非(first_oom_kill_step == None) → P2 / P3（首次 OOM kill 在第 3 步）
    not_none = p.filter_grid({"not": ("first_oom_kill_step", "==", None)})
    assert tuple(id(pt) for pt in not_none.points) == (id(p2), id(p3))
    assert not_none.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert not_none.values("oom_kills_total") == [1, 1]
    assert not_none.values("first_oom_kill_step") == [3, 3]

    # OR：oom_kills_total >= 1（P2 / P3）或 free_kb == 3250（P0 / P4）→ P0 / P2 / P3 / P4
    any_sub = p.filter_grid({"any": [("oom_kills_total", ">=", 1), ("free_kb", "==", 3_250)]})
    assert tuple(id(pt) for pt in any_sub.points) == (id(p0), id(p2), id(p3), id(p4))
    assert any_sub.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert any_sub.values("free_kb") == [3_250, 3_450, 3_475, 3_250]

    # 双重取反与平铺条件逐点一致
    dbl = p.filter_grid({"not": {"not": ("oom_kills_total", ">=", 1)}})
    plain = p.filter_grid(("oom_kills_total", ">=", 1))
    assert tuple(id(pt) for pt in dbl.points) == (id(p2), id(p3))
    assert tuple(id(pt) for pt in dbl.points) == tuple(id(pt) for pt in plain.points)
    assert dbl.axis_values == plain.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}

    # 空结果：oom_kills_total == 0 的四点 free_kb 都 <= 3375，不会 > 3400
    assert (
        _val_err(
            lambda: p.filter_grid(
                {"all": [("oom_kills_total", "==", 0), ("free_kb", ">", 3_400)]}
            )
        )
        == "按指标条件 oom_kills_total == 0 且 free_kb > 3400 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert len(p) == 6


# ---------------------------------------------------------------------------
# FU：走查 G 4 行代价-收益报告（cost_benefit）
# ---------------------------------------------------------------------------


def test_filter_expr_on_cost_benefit_report_walkthrough_g():
    """走查 FU：走查 G 4 行报告 —— OR / NOT / all(any(...), ...) 过滤、非数值字段与未知指标报错、空结果文案。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) OR：peak_some <= 23.0（A）或 peak_some >= 33.0（D）→ A / D，some 轴两值都保留
    or_sub = cb.filter_grid({"any": [("peak_some", "<=", 23.0), ("peak_some", ">=", 33.0)]})
    assert isinstance(or_sub, CostBenefitReport) and or_sub is not cb
    assert tuple(id(r) for r in or_sub.rows) == (id(r0), id(r3))
    assert tuple(id(pt) for pt in or_sub.grid.points) == (id(g0), id(g3))
    assert or_sub.some_thresholds == (6.0, 20.0)
    assert or_sub.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in or_sub.rows] == [23.0, 33.0]

    # 2) NOT：非(backpressure_steps >= 2) → C / D（steps == 1），some 轴收窄到 (20.0,)
    not_sub = cb.filter_grid({"not": ("backpressure_steps", ">=", 2)})
    assert tuple(id(r) for r in not_sub.rows) == (id(r2), id(r3))
    assert tuple(id(pt) for pt in not_sub.grid.points) == (id(g2), id(g3))
    assert not_sub.some_thresholds == (20.0,)
    assert not_sub.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in not_sub.rows] == [1, 1]

    # 3) all(any(bp_cms >= 4 或 peak_some >= 30), swap_cost == 2.56)：
    #    any 分支命中全部 4 行，再按 swap_cost == 2.56 留 B / D
    and_or = cb.filter_grid(
        {
            "all": [
                {"any": [("backpressure_compress_ms", ">=", 4.0), ("peak_some", ">=", 30.0)]},
                ("swap_cost_some_per_mb", "==", 2.56),
            ]
        }
    )
    assert tuple(id(r) for r in and_or.rows) == (id(r1), id(r3))
    assert tuple(id(pt) for pt in and_or.grid.points) == (id(g1), id(g3))
    assert and_or.some_thresholds == (6.0, 20.0)
    assert and_or.swap_cost_some_per_mb == (2.56,)
    assert [r.peak_some for r in and_or.rows] == [26.0, 33.0]

    # 4) 嵌套里行指标的报错原样透传：非数值字段 / 未知指标
    assert (
        _val_err(
            lambda: cb.filter_grid(
                {"all": [("compress_ms", ">=", 6.0), ("zram_compress_order", "==", "adj")]}
            )
        )
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert _val_err(lambda: cb.filter_grid({"not": ("bogus", ">=", 1)})) == "未知的 CostBenefitRow 指标 'bogus'"

    # 5) 空结果文案
    assert (
        _val_err(
            lambda: cb.filter_grid(
                {"all": [("peak_some", "<=", 23.0), ("backpressure_steps", "==", 1)]}
            )
        )
        == "按指标条件 peak_some <= 23.0 且 backpressure_steps == 1 过滤后没有任何行（当前报告共 4 行）"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                {"not": {"any": [("peak_some", "<=", 26.0), ("peak_some", ">=", 30.0)]}}
            )
        )
        == "按指标条件 非(peak_some <= 26.0 或 peak_some >= 30.0) 过滤后没有任何行（当前报告共 4 行）"
    )

    # 6) 原报告不被修改
    assert len(cb) == 4
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)


# ---------------------------------------------------------------------------
# FV：走查 Q 12 行 cgroup 代价-收益报告（memcg_cost_benefit）
# ---------------------------------------------------------------------------


def test_filter_expr_on_memcg_cost_benefit_report_walkthrough_q():
    """走查 FV：走查 Q 12 行报告 —— OR / NOT / 嵌套过滤、high_kb 轴元组收窄、空结果嵌套 NOT 文案。"""
    mq = _walk_q_report()
    assert len(mq) == 12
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
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    R = mq.rows
    GP = mq.grid.points

    # 1) OR：compress_ms >= 3.0（行 7 / 11）或 total_reclaimed_kb >= 800（行 6 / 7 / 10 / 11）→ 行 6 / 7 / 10 / 11
    or_sub = mq.filter_grid({"any": [("compress_ms", ">=", 3.0), ("total_reclaimed_kb", ">=", 800)]})
    assert isinstance(or_sub, MemcgCostBenefitReport) and or_sub is not mq
    assert tuple(id(r) for r in or_sub.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert tuple(id(pt) for pt in or_sub.grid.points) == (
        id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]),
    )
    assert or_sub.high_kb == (1_000, 1_600)
    assert or_sub.zram_limit_kb == (1_000,)
    assert or_sub.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in or_sub.rows] == [0.0, 4.5, 0.0, 3.0]

    # 2) NOT：非(high_kb == 0) → 行 4 ~ 11（8 行），三轴都保留原值
    not_sub = mq.filter_grid({"not": ("high_kb", "==", 0)})
    assert tuple(id(r) for r in not_sub.rows) == tuple(id(R[i]) for i in range(4, 12))
    assert tuple(id(pt) for pt in not_sub.grid.points) == tuple(id(GP[i]) for i in range(4, 12))
    assert not_sub.high_kb == (1_000, 1_600)
    assert not_sub.zram_limit_kb == (0, 1_000)
    assert not_sub.compress_ms_per_mb == (0.0, 5.12)
    assert [r.free_floor_kb for r in not_sub.rows] == [
        2_900, 2_900, 3_350, 3_350, 2_900, 2_900, 3_200, 3_200,
    ]

    # 3) all(not(high_kb == 0), free_floor_kb >= 3200) → 只有行 6 / 7 / 10 / 11（3350 / 3200）
    nested = mq.filter_grid(
        {"all": [{"not": ("high_kb", "==", 0)}, ("free_floor_kb", ">=", 3_200)]}
    )
    assert tuple(id(r) for r in nested.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert tuple(id(pt) for pt in nested.grid.points) == (
        id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]),
    )
    assert nested.high_kb == (1_000, 1_600)
    assert nested.zram_limit_kb == (1_000,)

    # 4) 嵌套 any(all(zram == 1000, cm == 5.12), compress_ms >= 3.0)：
    #    第一分支命中行 3 / 7 / 11（high 0 / 1000 / 1600），第二分支命中行 7 / 11 → 行 3 / 7 / 11
    mixed = mq.filter_grid(
        {
            "any": [
                {"all": [("zram_limit_kb", "==", 1_000), ("compress_ms_per_mb", "==", 5.12)]},
                ("compress_ms", ">=", 3.0),
            ]
        }
    )
    assert tuple(id(r) for r in mixed.rows) == (id(R[3]), id(R[7]), id(R[11]))
    assert tuple(id(pt) for pt in mixed.grid.points) == (id(GP[3]), id(GP[7]), id(GP[11]))
    assert mixed.high_kb == (0, 1_000, 1_600)
    assert mixed.zram_limit_kb == (1_000,)
    assert mixed.compress_ms_per_mb == (5.12,)
    assert [r.high_kb for r in mixed.rows] == [0, 1_000, 1_600]

    # 5) 空结果文案：compress_ms >= 3.0 的行都是 compress_ms_per_mb == 5.12
    assert (
        _val_err(
            lambda: mq.filter_grid(
                {
                    "all": [
                        ("compress_ms", ">=", 3.0),
                        {"not": ("compress_ms_per_mb", "==", 5.12)},
                    ]
                }
            )
        )
        == "按指标条件 compress_ms >= 3.0 且 (非(compress_ms_per_mb == 5.12)) 过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(
            lambda: mq.filter_grid(
                {"any": [("compress_ms", ">=", 9.0), ("high_kb", "==", 999)]}
            )
        )
        == "按指标条件 compress_ms >= 9.0 或 high_kb == 999 过滤后没有任何行（当前报告共 12 行）"
    )

    # 6) 原报告不被修改
    assert len(mq) == 12
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


# ---------------------------------------------------------------------------
# FW：check_filter_expr、嵌套深度上限、旧平铺契约不变、模块导出
# ---------------------------------------------------------------------------


def _nest_not(n: int, inner):
    cur = inner
    for _ in range(n):
        cur = {"not": cur}
    return cur


def test_filter_expr_check_filter_expr_depth_and_exports():
    """走查 FW：check_filter_expr 入口校验、嵌套深度上限 32、normalize_where / check_filter_where 不变、六模块导出同一套节点类。"""
    leaf = MetricWhere("k", ">=", 1)
    leaf_n = MetricWhere("n", "<", 5)

    # ---- check_filter_expr ----
    assert check_filter_expr(leaf) is leaf
    assert check_filter_expr(("kills", ">=", 1)) == MetricWhere("kills", ">=", 1)
    assert check_filter_expr(["kills", ">=", 1]) == MetricWhere("kills", ">=", 1)
    assert check_filter_expr({"any": [leaf, ("n", "<", 5)]}) == MetricAny((leaf, leaf_n))
    assert check_filter_expr({"not": {"not": leaf}}) == leaf
    assert check_filter_expr([{"all": [leaf, leaf_n]}]) == MetricAll((leaf, leaf_n))
    assert FILTER_GRID_NO_CONDITIONS == "filter_grid 至少需要一个指标条件（where）"
    for empty in (None, [], (), set(), iter([])):
        assert _val_err(lambda e=empty: check_filter_expr(e)) == FILTER_GRID_NO_CONDITIONS
    assert _val_err(lambda: check_filter_expr("x")) == (
        '指标条件 \'x\' 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    assert _val_err(lambda: check_filter_expr({"any": []})) == "逻辑条件 any 至少需要一个子条件"
    assert _val_err(lambda: check_filter_expr({"not": None})) == "逻辑条件 not 需要一个子条件，得到 None"

    # ---- 嵌套深度上限 32 ----
    assert normalize_filter(_nest_not(32, leaf)) == leaf
    assert normalize_filter(_nest_not(31, leaf)) == MetricNot(leaf)
    assert _val_err(lambda: normalize_filter(_nest_not(33, leaf))) == "指标条件嵌套超过最大深度 32"
    assert _val_err(lambda: check_filter_expr(_nest_not(33, leaf))) == "指标条件嵌套超过最大深度 32"
    assert _val_err(lambda: filter_by_metrics([], _nest_not(33, leaf), metric_getter=lambda p, n: 0)) == (
        "指标条件嵌套超过最大深度 32"
    )

    # ---- 旧 API 不变 ----
    assert normalize_where(leaf) == (leaf,)
    assert normalize_where([("k", ">=", 1), ("n", "<", 5)]) == (leaf, leaf_n)
    assert normalize_where(None) == ()
    assert (
        _val_err(lambda: normalize_where({"any": [leaf]}))
        == "指标条件映射需要且只包含 metric / op / value 三个键，得到 ['any']"
    )
    assert check_filter_where(leaf) == (leaf,)
    assert check_filter_where([("k", ">=", 1), ("n", "<", 5)]) == (leaf, leaf_n)
    assert _val_err(lambda: check_filter_where(None)) == FILTER_GRID_NO_CONDITIONS
    assert _val_err(lambda: check_filter_where([])) == FILTER_GRID_NO_CONDITIONS
    assert describe_where((leaf,)) == "k >= 1"
    assert describe_where(()) == "（空）"

    # ---- 六个模块导出同一套节点类 ----
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        assert mod.MetricWhere is filter_mod.MetricWhere
        assert mod.MetricNot is filter_mod.MetricNot
        assert mod.MetricAll is filter_mod.MetricAll
        assert mod.MetricAny is filter_mod.MetricAny
    assert memcg_global_whatif_mod.describe_filter is filter_mod.describe_filter
    assert memcg_global_cost_benefit_mod.describe_filter is filter_mod.describe_filter
