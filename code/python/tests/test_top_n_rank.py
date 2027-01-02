"""`filter_grid` 之后的按指标排序 Top-N（`top_grid`）自测（7.44；knowledge/04 第 4.29 节）。

7.41 ~ 7.43 把派生指标筛选从「单指标 AND」升级到 `all / any / not` 布尔组合嵌套，但只有筛选没有排序：
想回答「换出代价最低的前 3 个点」「收益最大的前 5 行」还得自己 `values()` 再手排。7.44 在公共查询层
`whatif_query` 新增纯函数 `rank_points` / `top_points` / `check_top_n`，六个 what-if / 代价-收益结果类
（`lmkd_whatif.WhatIfResult` / `memcg_whatif.MemcgWhatIfResult` / `cost_benefit.CostBenefitReport` /
`memcg_cost_benefit.MemcgCostBenefitReport` / `memcg_global_whatif.MemcgGlobalWhatIfResult` /
`memcg_global_cost_benefit.MemcgGlobalCostBenefitReport`）各加一个 `top_grid(metric, n, *, maximize=False)`。

走查 FX ~ GC：
- FX 纯层 `whatif_query.rank_points / top_points / check_top_n`：升序 / 降序、并列稳定保原序、float 化、
  生成器入参、`n` 截断 / 超过点数、`metric` / `maximize` / `n` 校验与校验顺序、`None` / 非数值 / `NaN` /
  未知指标报错文案、六个模块委托同一 `top_points`；
- FY 走查 D 2×2 `lmkd_whatif.WhatIfResult.top_grid`：`kills [1, 0, 0, 0]`、`reclaimed_file_kb
  [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`——
  升序 / `maximize=True`、并列稳定、轴收窄、`n` 超过点数、`None` 指标报错、未知指标、`filter_grid` 链式；
- FZ 走查 O 6 点与走查 P 6 点 `memcg_whatif.MemcgWhatIfResult.top_grid`：`group.bg.throttled_steps
  [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350,
  2 900, 3 200]` 与 `oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、
  `free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`；
- GA 走查 G 4 行 `cost_benefit.CostBenefitReport.top_grid`：`peak_some [23.0, 26.0, 30.0, 33.0]`、
  `backpressure_steps [2, 2, 1, 1]`、`compress_ms` 全 6.0（并列稳定）、`swap_cost_some_per_mb` 轴收窄、
  非数值字段 / 未知指标报错、`filter_grid` 链式；
- GB 走查 Q 12 行 `memcg_cost_benefit.MemcgCostBenefitReport.top_grid`：`compress_ms` 行 7 = 4.5 / 行 11
  = 3.0、`free_floor_kb` 行 6/7 = 3350、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200,
  800, 800]`——升 / 降序、并列稳定、`high_kb` 等轴元组收窄、`n = 10` 并列跨行稳定、`compress_ms_per_mb`
  并列取前 2 行（跳过 0.0 行）、未知指标、链式；
- GC 整机联动两层：what-if CP 2×2（`min_adj [800, 850] × kill_timeout_ms [0, 1 000]`，
  `lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）与
  代价-收益报告 DI 3 行（`low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1 000, 2 000)`，
  `lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`）——升 / 降序、轴收窄、`None` 派生指标、
  未知指标 / `first_under_min_step` 不在行摘要、子报告视图（`kills_by_pid`）、`filter_grid` 链式、原对象不变。
"""
from types import SimpleNamespace

import pytest

import sysperf.cost_benefit as cost_benefit_mod
import sysperf.lmkd_whatif as lmkd_whatif_mod
import sysperf.memcg_cost_benefit as memcg_cost_benefit_mod
import sysperf.memcg_global_cost_benefit as memcg_global_cost_benefit_mod
import sysperf.memcg_global_whatif as memcg_global_whatif_mod
import sysperf.memcg_whatif as memcg_whatif_mod
import sysperf.whatif_query as whatif_query
from sysperf.cost_benefit import CostBenefitReport, run_cost_benefit_scan
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfResult, run_grid
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from sysperf.memcg_cost_benefit import MemcgCostBenefitReport, run_memcg_cost_benefit_scan
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan
from sysperf.memcg_global_whatif import run_memcg_global_grid
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.whatif_query import check_top_n, numeric_metric, rank_points, top_points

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


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_logic_expr / test_memcg_global_metric_filter 同口径）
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


# ---- 整机联动两层（7.29 走查 CI 底座，与 test_memcg_global_metric_filter 同口径） ----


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
# FX：纯层（rank_points / top_points / check_top_n）
# ---------------------------------------------------------------------------


def _synth(name, value):
    return SimpleNamespace(name=name, summary={"m": value})


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise KeyError(metric)
    return point.summary[metric]


def test_rank_top_points_pure_layer():
    """走查 FX：whatif_query.rank_points / top_points / check_top_n —— 稳定排序、并列、n 截断、报错文案。"""
    # ---- 六个模块委托同一份 whatif_query.top_points ----
    assert rank_points is whatif_query.rank_points
    assert top_points is whatif_query.top_points
    assert check_top_n is whatif_query.check_top_n
    assert numeric_metric is whatif_query.numeric_metric
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        assert mod.top_points is top_points

    a, b, c, d, e = (
        _synth("a", 2),
        _synth("b", 1),
        _synth("c", 2),
        _synth("d", 3),
        _synth("e", 1),
    )
    pts = [a, b, c, d, e]
    getter = _synth_getter

    # ---- 升序（默认）：并列保持原顺序，指标值转 float ----
    ranked = rank_points(pts, "m", metric_value=getter)
    assert [(p.name, v) for p, v in ranked] == [
        ("b", 1.0),
        ("e", 1.0),
        ("a", 2.0),
        ("c", 2.0),
        ("d", 3.0),
    ]
    assert all(isinstance(v, float) for _p, v in ranked)
    assert tuple(id(p) for p, _v in ranked) == (id(b), id(e), id(a), id(c), id(d))

    # ---- 降序（maximize=True）：并列同样保持原顺序（a 在 c 前、b 在 e 前） ----
    desc = rank_points(pts, "m", maximize=True, metric_value=getter)
    assert [(p.name, v) for p, v in desc] == [
        ("d", 3.0),
        ("a", 2.0),
        ("c", 2.0),
        ("b", 1.0),
        ("e", 1.0),
    ]
    assert tuple(id(p) for p, _v in desc) == (id(d), id(a), id(c), id(b), id(e))

    # ---- 不改入参；接受生成器 / 元组；负值与小数原样保留 ----
    assert [p.name for p in pts] == ["a", "b", "c", "d", "e"]
    gen = rank_points((p for p in pts), "m", metric_value=getter)
    assert [(p.name, v) for p, v in gen] == [(p.name, v) for p, v in ranked]
    assert rank_points(tuple(pts), "m", metric_value=getter) == ranked
    f1, f2 = _synth("f1", 0.5), _synth("f2", -1.25)
    assert [(p.name, v) for p, v in rank_points([f1, f2], "m", metric_value=getter)] == [
        ("f2", -1.25),
        ("f1", 0.5),
    ]
    assert [(p.name, v) for p, v in rank_points([f1, f2], "m", maximize=True, metric_value=getter)] == [
        ("f1", 0.5),
        ("f2", -1.25),
    ]

    # ---- top_points：截断 / n 超过点数 / 降序 / 单点 ----
    top2 = top_points(pts, "m", 2, metric_value=getter)
    assert [(p.name, v) for p, v in top2] == [("b", 1.0), ("e", 1.0)]
    assert tuple(id(p) for p, _v in top2) == (id(b), id(e))
    assert [
        (p.name, v) for p, v in top_points(pts, "m", 3, maximize=True, metric_value=getter)
    ] == [("d", 3.0), ("a", 2.0), ("c", 2.0)]
    assert [
        (p.name, v) for p, v in top_points(pts, "m", 5, metric_value=getter)
    ] == [(p.name, v) for p, v in ranked]
    assert [
        (p.name, v) for p, v in top_points(pts, "m", 99, metric_value=getter)
    ] == [(p.name, v) for p, v in ranked]
    assert top_points([d], "m", 3, metric_value=getter) == [(d, 3.0)]
    assert [p.name for p in pts] == ["a", "b", "c", "d", "e"]

    # ---- check_top_n ----
    assert check_top_n(1) == 1
    assert check_top_n(10) == 10
    for bad in (0, -1, -10, 1.5, True, False, "2", None):
        assert _val_err(lambda bad=bad: check_top_n(bad)) == f"n 必须是 >= 1 的整数，得到 {bad!r}"
        assert (
            _val_err(lambda bad=bad: top_points(pts, "m", bad, metric_value=getter))
            == f"n 必须是 >= 1 的整数，得到 {bad!r}"
        )

    # ---- metric / maximize 校验 ----
    for bad_metric in ("", None, 5, ["m"]):
        assert (
            _val_err(lambda bm=bad_metric: rank_points(pts, bm, metric_value=getter))
            == f"metric 必须是非空字符串，得到 {bad_metric!r}"
        )
        assert (
            _val_err(lambda bm=bad_metric: top_points(pts, bm, 1, metric_value=getter))
            == f"metric 必须是非空字符串，得到 {bad_metric!r}"
        )
    for bad_max in ("yes", 1, 0, None, (True,)):
        assert (
            _val_err(
                lambda bm=bad_max: rank_points(pts, "m", maximize=bm, metric_value=getter)
            )
            == f"maximize 必须是 bool，得到 {bad_max!r}"
        )
        assert (
            _val_err(
                lambda bm=bad_max: top_points(pts, "m", 1, maximize=bm, metric_value=getter)
            )
            == f"maximize 必须是 bool，得到 {bad_max!r}"
        )

    # ---- 校验顺序：metric → maximize → n → points 非空 ----
    assert (
        _val_err(lambda: top_points([], "", 0, maximize="x", metric_value=getter))
        == "metric 必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: top_points([], "m", 0, maximize="x", metric_value=getter))
        == "maximize 必须是 bool，得到 'x'"
    )
    assert (
        _val_err(lambda: top_points([], "m", 0, metric_value=getter))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert _val_err(lambda: rank_points([], "m", metric_value=getter)) == "points 不能为空"
    assert _val_err(lambda: top_points([], "m", 2, metric_value=getter)) == "points 不能为空"

    # ---- 未知指标：getter 自带报错原样抛 ----
    with pytest.raises(KeyError):
        rank_points(pts, "zzz", metric_value=getter)
    with pytest.raises(KeyError):
        top_points(pts, "zzz", 1, metric_value=getter)

    # ---- None → 与 best_point 逐字一致；非数值 → numeric_metric；NaN ----
    n_ok, n_none = _synth("ok", 1), _synth("none", None)
    none_msg = "指标 'm' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    assert _val_err(lambda: rank_points([n_ok, n_none], "m", metric_value=getter)) == none_msg
    assert _val_err(lambda: rank_points([n_none], "m", maximize=True, metric_value=getter)) == none_msg
    assert _val_err(lambda: top_points([n_none], "m", 1, maximize=True, metric_value=getter)) == none_msg
    for bad_val, bad_repr in (("x", "'x'"), (True, "True"), ([1], "[1]")):
        assert (
            _val_err(
                lambda bv=bad_val: rank_points([_synth("bad", bv)], "m", metric_value=getter)
            )
            == f"指标 'm' 不是数值: {bad_repr}"
        )
        assert (
            _val_err(
                lambda bv=bad_val: top_points(
                    [_synth("bad", bv)], "m", 1, maximize=True, metric_value=getter
                )
            )
            == f"指标 'm' 不是数值: {bad_repr}"
        )
    nan_pt = _synth("nan", float("nan"))
    assert (
        _val_err(lambda: rank_points([n_ok, nan_pt], "m", metric_value=getter))
        == "指标 'm' 在该点为 NaN，无法排序"
    )
    assert (
        _val_err(lambda: rank_points([nan_pt, n_ok], "m", metric_value=getter))
        == "指标 'm' 在该点为 NaN，无法排序"
    )
    assert (
        _val_err(
            lambda: top_points([nan_pt, n_ok], "m", 1, maximize=True, metric_value=getter)
        )
        == "指标 'm' 在该点为 NaN，无法排序"
    )


# ---------------------------------------------------------------------------
# FY：走查 D 2×2 网格上的 top_grid
# ---------------------------------------------------------------------------


def test_top_grid_on_walkthrough_d_lmkd():
    """走查 FY：走查 D 4 点网格 —— 升 / 降序 Top-N、并列稳定、轴收窄、None / 未知指标报错、filter_grid 链式。"""
    result = _walk_d_grid()
    assert len(result) == 4
    assert result.axis_names == (SOME, THRASH)
    assert result.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert result.values("kills") == [1, 0, 0, 0]
    assert result.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert result.values("backpressure_steps") == [0, 0, 2, 2]
    assert result.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = result.points
    assert [p.params[SOME] for p in result.points] == [40.0, 40.0, 6.0, 6.0]
    assert [p.params[THRASH] for p in result.points] == [50.0, 300.0, 50.0, 300.0]

    # 1) 默认越小越好：kills 升序 → P1 / P2 / P3 并列 0，取前 2 留 P1 / P2（并列保原序）
    sub = result.top_grid("kills", 2)
    assert isinstance(sub, WhatIfResult) and sub is not result
    assert tuple(id(p) for p in sub.points) == (id(p1), id(p2))
    assert sub.axis_names == result.axis_names
    assert sub.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert sub.values("kills") == [0, 0]
    assert sub.values("first_kill_step") == [None, None]
    assert len(sub) == 2

    # 2) maximize=True：reclaimed_file_kb 降序 → P2 / P3 并列 800 排在 P0 / P1 前，两轴都收窄
    big = result.top_grid("reclaimed_file_kb", 2, maximize=True)
    assert big is not result and big is not sub
    assert tuple(id(p) for p in big.points) == (id(p2), id(p3))
    assert big.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert big.values("reclaimed_file_kb") == [800, 800]
    assert big.values("backpressure_steps") == [2, 2]

    # 3) 全量升序：n == 点数 → 原网格顺序；n 超过点数 → 返回全排序（并列稳定跨组）
    full = result.top_grid("reclaimed_file_kb", 4)
    assert tuple(id(p) for p in full.points) == (id(p0), id(p1), id(p2), id(p3))
    assert full.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    over = result.top_grid("reclaimed_file_kb", 99, maximize=True)
    assert tuple(id(p) for p in over.points) == (id(p2), id(p3), id(p0), id(p1))
    assert over.values("reclaimed_file_kb") == [800, 800, 600, 600]
    assert over.values("kills") == [0, 0, 1, 0]

    # 4) 并列取先出现：backpressure_steps 降序 P2 / P3 并列 2 → 前 1 名是 P2，两轴收窄成单值
    top1 = result.top_grid("backpressure_steps", 1, maximize=True)
    assert tuple(id(p) for p in top1.points) == (id(p2),)
    assert top1.axis_values == {SOME: (6.0,), THRASH: (50.0,)}
    assert top1.values("backpressure_steps") == [2]
    assert top1.values("first_kill_step") == [None]
    # 单点子网格上的查询照常可用
    assert top1.best("reclaimed_file_kb").params == {SOME: 6.0, THRASH: 50.0}
    assert top1.marginal(SOME, "reclaimed_file_kb") == {6.0: 800.0}

    # 5) filter_grid 之后再 top_grid：先筛掉 P0（有 kill 的点），再按回收量降序取第 1 → P2
    no_kill = result.filter_grid({"not": ("kills", ">=", 1)})
    assert tuple(id(p) for p in no_kill.points) == (id(p1), id(p2), id(p3))
    chained = no_kill.top_grid("reclaimed_file_kb", 1, maximize=True)
    assert isinstance(chained, WhatIfResult) and chained is not no_kill
    assert tuple(id(p) for p in chained.points) == (id(p2),)
    assert chained.axis_values == {SOME: (6.0,), THRASH: (50.0,)}
    assert chained.values("reclaimed_file_kb") == [800]

    # 6) 报错：None 指标 / 未知指标 / n / maximize / metric
    assert (
        _val_err(lambda: result.top_grid("first_kill_step", 1))
        == "指标 'first_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: result.top_grid("first_kill_step", 4, maximize=True))
        == "指标 'first_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: result.top_grid("bogus", 1))
        == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert _val_err(lambda: result.top_grid("kills", 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert _val_err(lambda: result.top_grid("kills", True)) == "n 必须是 >= 1 的整数，得到 True"
    assert _val_err(lambda: result.top_grid("kills", 1.5)) == "n 必须是 >= 1 的整数，得到 1.5"
    assert (
        _val_err(lambda: result.top_grid("kills", 1, maximize="yes"))
        == "maximize 必须是 bool，得到 'yes'"
    )
    assert _val_err(lambda: result.top_grid("", 1)) == "metric 必须是非空字符串，得到 ''"

    # 7) 原结果不被修改
    assert len(result) == 4
    assert result.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert tuple(id(p) for p in result.points) == (id(p0), id(p1), id(p2), id(p3))


# ---------------------------------------------------------------------------
# FZ：走查 O / P 网格上的 top_grid（memcg_whatif）
# ---------------------------------------------------------------------------


def test_top_grid_on_walkthrough_o_and_p_memcg():
    """走查 FZ：走查 O 6 点与走查 P 6 点 —— 升 / 降序 Top-N、轴收窄、None / 未知指标、filter_grid 链式。"""
    # ---- 走查 O ----
    o = _walk_o_grid()
    assert len(o) == 6
    assert isinstance(o, MemcgWhatIfResult)
    assert o.axis_names == (BG_HIGH, ZRAM)
    assert o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = o.points

    # 1) free_kb 升序：O0 / O1 并列 2 700 → 前 2 留 O0 / O1，high_kb 收窄到 (0,)
    low_fg = o.top_grid("free_kb", 2)
    assert isinstance(low_fg, MemcgWhatIfResult) and low_fg is not o
    assert tuple(id(p) for p in low_fg.points) == (id(o0), id(o1))
    assert low_fg.axis_names == o.axis_names
    assert low_fg.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
    assert low_fg.values("free_kb") == [2_700, 2_700]
    assert len(low_fg) == 2

    # 2) free_kb 降序前 3：O3 (3 350) → O5 (3 200) → 2 900 并列取先出现的 O2
    high_fg = o.top_grid("free_kb", 3, maximize=True)
    assert tuple(id(p) for p in high_fg.points) == (id(o3), id(o5), id(o2))
    assert high_fg.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert high_fg.values("free_kb") == [3_350, 3_200, 2_900]
    assert high_fg.values("group.bg.throttled_steps") == [1, 0, 3]
    assert high_fg.values("group.bg.swapped_kb") == [900, 600, 0]

    # 3) group.bg.throttled_steps 降序前 2：O2 (3) → O4 (2)，zram_limit_kb 收窄到 (0,)
    throttled = o.top_grid("group.bg.throttled_steps", 2, maximize=True)
    assert tuple(id(p) for p in throttled.points) == (id(o2), id(o4))
    assert throttled.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert throttled.values("group.bg.throttled_steps") == [3, 2]
    assert throttled.values("free_kb") == [2_900, 2_900]

    # 4) group.bg.throttled_steps 升序前 3：O0 / O1 / O5 并列 0（保原序）
    quiet = o.top_grid("group.bg.throttled_steps", 3)
    assert tuple(id(p) for p in quiet.points) == (id(o0), id(o1), id(o5))
    assert quiet.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert quiet.values("group.bg.throttled_steps") == [0, 0, 0]
    assert quiet.values("group.bg.swapped_kb") == [0, 0, 600]

    # 5) group.bg.swapped_kb 降序前 2：O3 (900) → O5 (600)，zram_limit_kb 收窄到 (1 000,)
    swapped = o.top_grid("group.bg.swapped_kb", 2, maximize=True)
    assert tuple(id(p) for p in swapped.points) == (id(o3), id(o5))
    assert swapped.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert swapped.values("group.bg.swapped_kb") == [900, 600]

    # 6) filter_grid 之后 top_grid：筛掉 throttled == 0 的 O0 / O1 / O5，剩 O2 / O3 / O4 再按节流步数升序取第 1 → O3
    sub = o.filter_grid({"not": ("group.bg.throttled_steps", "==", 0)})
    assert tuple(id(p) for p in sub.points) == (id(o2), id(o3), id(o4))
    chained = sub.top_grid("group.bg.throttled_steps", 1)
    assert isinstance(chained, MemcgWhatIfResult) and chained is not sub
    assert tuple(id(p) for p in chained.points) == (id(o3),)
    assert chained.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    assert chained.values("group.bg.throttled_steps") == [1]

    # 7) 报错：未知指标 / n / maximize / metric
    assert (
        _val_err(lambda: o.top_grid("bogus", 1))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert _val_err(lambda: o.top_grid("free_kb", 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert _val_err(lambda: o.top_grid("free_kb", False)) == "n 必须是 >= 1 的整数，得到 False"
    assert _val_err(lambda: o.top_grid("free_kb", 2.0)) == "n 必须是 >= 1 的整数，得到 2.0"
    assert (
        _val_err(lambda: o.top_grid("free_kb", 1, maximize=1))
        == "maximize 必须是 bool，得到 1"
    )
    assert _val_err(lambda: o.top_grid("", 1)) == "metric 必须是非空字符串，得到 ''"
    # 原结果不被修改
    assert o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert tuple(id(p) for p in o.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))

    # ---- 走查 P ----
    p = _walk_p_grid()
    assert len(p) == 6
    assert p.axis_names == (APP_MAX, CR)
    assert p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = p.points

    # 8) free_kb 升序前 2：P0 / P4 并列 3 250，max_kb 两值都保留、compress_ratio 收窄到 (2.0,)
    low_p = p.top_grid("free_kb", 2)
    assert tuple(id(pt) for pt in low_p.points) == (id(p0), id(p4))
    assert low_p.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert low_p.values("free_kb") == [3_250, 3_250]
    assert low_p.values("oom_kills_total") == [0, 0]

    # 9) free_kb 降序前 2：P3 (3 475) → P2 (3 450)，max_kb 收窄到 (1 300,)
    high_p = p.top_grid("free_kb", 2, maximize=True)
    assert tuple(id(pt) for pt in high_p.points) == (id(p3), id(p2))
    assert high_p.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert high_p.values("free_kb") == [3_475, 3_450]
    assert high_p.values("first_oom_kill_step") == [3, 3]

    # 10) oom_kills_total 升序前 1 / 降序前 2（并列 1 的 P2 / P3）
    few = p.top_grid("oom_kills_total", 1)
    assert tuple(id(pt) for pt in few.points) == (id(p0),)
    assert few.axis_values == {APP_MAX: (0,), CR: (2.0,)}
    assert few.values("oom_kills_total") == [0]
    many = p.top_grid("oom_kills_total", 2, maximize=True)
    assert tuple(id(pt) for pt in many.points) == (id(p2), id(p3))
    assert many.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert many.values("oom_kills_total") == [1, 1]

    # 11) 全量升序（n == 点数）：并列稳定 → P0 / P4 (3 250) → P1 / P5 (3 375) → P2 → P3
    full_p = p.top_grid("free_kb", 6)
    assert tuple(id(pt) for pt in full_p.points) == (id(p0), id(p4), id(p1), id(p5), id(p2), id(p3))
    assert full_p.values("free_kb") == [3_250, 3_250, 3_375, 3_375, 3_450, 3_475]
    assert full_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}

    # 12) filter_grid 之后 top_grid：只留发生过 OOM kill 的 P2 / P3，再按 free_kb 降序取第 1 → P3
    killed = p.filter_grid({"not": ("first_oom_kill_step", "==", None)})
    assert tuple(id(pt) for pt in killed.points) == (id(p2), id(p3))
    chained_p = killed.top_grid("free_kb", 1, maximize=True)
    assert isinstance(chained_p, MemcgWhatIfResult) and chained_p is not p
    assert tuple(id(pt) for pt in chained_p.points) == (id(p3),)
    assert chained_p.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    assert chained_p.values("free_kb") == [3_475]

    # 13) 报错：None 指标 / 未知指标 / n / maximize
    assert (
        _val_err(lambda: p.top_grid("first_oom_kill_step", 1))
        == "指标 'first_oom_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: p.top_grid("first_oom_kill_step", 6, maximize=True))
        == "指标 'first_oom_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: p.top_grid("bogus", 1))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert _val_err(lambda: p.top_grid("oom_kills_total", 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert (
        _val_err(lambda: p.top_grid("oom_kills_total", 1, maximize=0))
        == "maximize 必须是 bool，得到 0"
    )
    # 原结果不被修改
    assert p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert tuple(id(pt) for pt in p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))


# ---------------------------------------------------------------------------
# GA：走查 G 4 行代价-收益报告（cost_benefit）
# ---------------------------------------------------------------------------


def test_top_grid_on_cost_benefit_report_walkthrough_g():
    """走查 GA：走查 G 4 行报告 —— 升 / 降序 Top-N、并列稳定、REPORT_FIELD_AXES 收窄、报错、链式。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) peak_some 升序前 2：A (23.0) → B (26.0)，some 轴收窄到 (6.0,)，swap 轴两值都保留
    low = cb.top_grid("peak_some", 2)
    assert isinstance(low, CostBenefitReport) and low is not cb
    assert tuple(id(r) for r in low.rows) == (id(r0), id(r1))
    assert tuple(id(pt) for pt in low.grid.points) == (id(g0), id(g1))
    assert low.some_thresholds == (6.0,)
    assert low.swap_cost_some_per_mb == (0.0, 2.56)
    assert low.grid.axis_values == {SOME: (6.0,), SWAP_COST_CB: (0.0, 2.56)}
    assert [r.peak_some for r in low.rows] == [23.0, 26.0]
    assert [r.compress_ms for r in low.rows] == [6.0, 6.0]
    assert low.grid.values("backpressure_steps") == [2, 2]

    # 2) peak_some 降序前 2：D (33.0) → C (30.0)，some 轴收窄到 (20.0,)，行按排名顺序 [D, C]
    high = cb.top_grid("peak_some", 2, maximize=True)
    assert tuple(id(r) for r in high.rows) == (id(r3), id(r2))
    assert tuple(id(pt) for pt in high.grid.points) == (id(g3), id(g2))
    assert high.some_thresholds == (20.0,)
    assert high.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in high.rows] == [33.0, 30.0]
    assert [r.backpressure_steps for r in high.rows] == [1, 1]

    # 3) compress_ms 四行全并列 6.0：降序前 3 仍按原报告顺序取 A / B / C（稳定排序）
    ties = cb.top_grid("compress_ms", 3, maximize=True)
    assert tuple(id(r) for r in ties.rows) == (id(r0), id(r1), id(r2))
    assert tuple(id(pt) for pt in ties.grid.points) == (id(g0), id(g1), id(g2))
    assert ties.some_thresholds == (6.0, 20.0)
    assert ties.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.compress_ms for r in ties.rows] == [6.0, 6.0, 6.0]

    # 4) backpressure_steps 降序前 2：A / B 并列 2 → 保原顺序；some 轴 (6.0,)
    bp = cb.top_grid("backpressure_steps", 2, maximize=True)
    assert tuple(id(r) for r in bp.rows) == (id(r0), id(r1))
    assert bp.some_thresholds == (6.0,)
    assert bp.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in bp.rows] == [2, 2]
    assert [r.backpressure_compress_ms for r in bp.rows] == [4.0, 4.0]

    # 5) 轴快照字段也可当排序键：swap_cost_some_per_mb 降序前 2 → B / D 并列 2.56（保原序）
    swap = cb.top_grid("swap_cost_some_per_mb", 2, maximize=True)
    assert tuple(id(r) for r in swap.rows) == (id(r1), id(r3))
    assert swap.some_thresholds == (6.0, 20.0)
    assert swap.swap_cost_some_per_mb == (2.56,)
    assert swap.grid.axis_values == {SOME: (6.0, 20.0), SWAP_COST_CB: (2.56,)}
    assert [r.peak_some for r in swap.rows] == [26.0, 33.0]

    # 6) n 超过行数：peak_some 升序全量 = 原顺序 A / B / C / D
    all_rows = cb.top_grid("peak_some", 99)
    assert tuple(id(r) for r in all_rows.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert all_rows.some_thresholds == (6.0, 20.0)
    assert all_rows.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in all_rows.rows] == [23.0, 26.0, 30.0, 33.0]

    # 7) filter_grid 之后 top_grid：先 OR 留 A / D，再按 peak_some 降序取第 1 → D，两轴都收窄成单值
    or_sub = cb.filter_grid({"any": [("peak_some", "<=", 23.0), ("peak_some", ">=", 33.0)]})
    assert tuple(id(r) for r in or_sub.rows) == (id(r0), id(r3))
    chained = or_sub.top_grid("peak_some", 1, maximize=True)
    assert isinstance(chained, CostBenefitReport) and chained is not or_sub
    assert tuple(id(r) for r in chained.rows) == (id(r3),)
    assert tuple(id(pt) for pt in chained.grid.points) == (id(g3),)
    assert chained.some_thresholds == (20.0,)
    assert chained.swap_cost_some_per_mb == (2.56,)
    assert [r.peak_some for r in chained.rows] == [33.0]
    # 子报告上的既有查询照常可用
    assert chained.rows_by_threshold(20.0) == [r3]
    assert chained.pareto() == [r3]
    assert chained.grid.values("backpressure_steps") == [1]

    # 8) 报错：未知指标 / 非数值字段 / n / maximize / metric
    assert _val_err(lambda: cb.top_grid("bogus", 1)) == "未知的 CostBenefitRow 指标 'bogus'"
    assert (
        _val_err(lambda: cb.top_grid("zram_compress_order", 1))
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert _val_err(lambda: cb.top_grid("peak_some", 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert _val_err(lambda: cb.top_grid("peak_some", True)) == "n 必须是 >= 1 的整数，得到 True"
    assert (
        _val_err(lambda: cb.top_grid("peak_some", 1, maximize="yes"))
        == "maximize 必须是 bool，得到 'yes'"
    )
    assert _val_err(lambda: cb.top_grid("", 1)) == "metric 必须是非空字符串，得到 ''"

    # 9) 原报告不被修改
    assert len(cb) == 4
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert tuple(id(r) for r in cb.rows) == (id(r0), id(r1), id(r2), id(r3))


# ---------------------------------------------------------------------------
# GB：走查 Q 12 行 cgroup 代价-收益报告（memcg_cost_benefit）
# ---------------------------------------------------------------------------


def test_top_grid_on_memcg_cost_benefit_report_walkthrough_q():
    """走查 GB：走查 Q 12 行报告 —— 升 / 降序 Top-N、并列跨行稳定、high_kb 等轴收窄、报错、链式。"""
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
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    R = mq.rows
    GP = mq.grid.points

    # 1) compress_ms 降序前 3：行 7 (4.5) → 行 11 (3.0) → 0.0 并列里最先出现的行 0
    top3 = mq.top_grid("compress_ms", 3, maximize=True)
    assert isinstance(top3, MemcgCostBenefitReport) and top3 is not mq
    assert tuple(id(r) for r in top3.rows) == (id(R[7]), id(R[11]), id(R[0]))
    assert tuple(id(pt) for pt in top3.grid.points) == (id(GP[7]), id(GP[11]), id(GP[0]))
    assert [r.compress_ms for r in top3.rows] == [4.5, 3.0, 0.0]
    assert top3.high_kb == (0, 1_000, 1_600)
    assert top3.zram_limit_kb == (0, 1_000)
    assert top3.compress_ms_per_mb == (0.0, 5.12)
    assert top3.grid.axis_values == {
        "group.bg.high_kb": (0, 1_000, 1_600),
        "memcg.zram_limit_kb": (0, 1_000),
        "memcg.compress_ms_per_mb": (0.0, 5.12),
    }
    assert top3.grid.values("free_floor_kb") == [3_350, 3_200, 2_700]

    # 2) free_floor_kb 降序前 2：行 6 / 7 并列 3 350（保原序），high / zram 都收窄到 (1 000,)
    best_floor = mq.top_grid("free_floor_kb", 2, maximize=True)
    assert tuple(id(r) for r in best_floor.rows) == (id(R[6]), id(R[7]))
    assert tuple(id(pt) for pt in best_floor.grid.points) == (id(GP[6]), id(GP[7]))
    assert best_floor.high_kb == (1_000,)
    assert best_floor.zram_limit_kb == (1_000,)
    assert best_floor.compress_ms_per_mb == (0.0, 5.12)
    assert [r.free_floor_kb for r in best_floor.rows] == [3_350, 3_350]

    # 3) total_reclaimed_kb 升序前 2：行 0 / 1 并列 0 → high_kb 收窄到 (0,)、zram 收窄到 (0,)
    none_reclaim = mq.top_grid("total_reclaimed_kb", 2)
    assert tuple(id(r) for r in none_reclaim.rows) == (id(R[0]), id(R[1]))
    assert tuple(id(pt) for pt in none_reclaim.grid.points) == (id(GP[0]), id(GP[1]))
    assert none_reclaim.high_kb == (0,)
    assert none_reclaim.zram_limit_kb == (0,)
    assert none_reclaim.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in none_reclaim.rows] == [0, 0]

    # 4) total_reclaimed_kb 降序前 2：行 6 / 7 并列 1 100 → high / zram 收窄到 (1 000,)
    most_reclaim = mq.top_grid("total_reclaimed_kb", 2, maximize=True)
    assert tuple(id(r) for r in most_reclaim.rows) == (id(R[6]), id(R[7]))
    assert most_reclaim.high_kb == (1_000,)
    assert most_reclaim.zram_limit_kb == (1_000,)
    assert most_reclaim.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in most_reclaim.rows] == [1_100, 1_100]

    # 5) total_reclaimed_kb 降序前 10：1 100 并列 (6, 7) → 800 并列 (10, 11) → 200 并列 (4, 5, 8, 9) → 0 并列取先 (0, 1)
    top10 = mq.top_grid("total_reclaimed_kb", 10, maximize=True)
    assert tuple(id(r) for r in top10.rows) == tuple(
        id(R[i]) for i in (6, 7, 10, 11, 4, 5, 8, 9, 0, 1)
    )
    assert tuple(id(pt) for pt in top10.grid.points) == tuple(
        id(GP[i]) for i in (6, 7, 10, 11, 4, 5, 8, 9, 0, 1)
    )
    assert top10.high_kb == (0, 1_000, 1_600)
    assert top10.zram_limit_kb == (0, 1_000)
    assert top10.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in top10.rows] == [
        1_100, 1_100, 800, 800, 200, 200, 200, 200, 0, 0,
    ]
    assert len(top10) == 10

    # 6) 轴快照字段也可当排序键：compress_ms_per_mb 降序前 2 → 5.12 并列取先出现的行 1 / 行 3（跳过 0.0 行）
    cm_axis = mq.top_grid("compress_ms_per_mb", 2, maximize=True)
    assert tuple(id(r) for r in cm_axis.rows) == (id(R[1]), id(R[3]))
    assert tuple(id(pt) for pt in cm_axis.grid.points) == (id(GP[1]), id(GP[3]))
    assert cm_axis.high_kb == (0,)
    assert cm_axis.zram_limit_kb == (0, 1_000)
    assert cm_axis.compress_ms_per_mb == (5.12,)
    assert [r.high_kb for r in cm_axis.rows] == [0, 0]

    # 7) n 超过行数：total_reclaimed_kb 升序全量 12 行 —— 0 并列 (0, 1, 2, 3) → 200 并列 (4, 5, 8, 9)
    #    → 800 并列 (10, 11) → 1 100 并列 (6, 7)
    full = mq.top_grid("total_reclaimed_kb", 99)
    assert tuple(id(r) for r in full.rows) == tuple(
        id(R[i]) for i in (0, 1, 2, 3, 4, 5, 8, 9, 10, 11, 6, 7)
    )
    assert tuple(id(pt) for pt in full.grid.points) == tuple(
        id(GP[i]) for i in (0, 1, 2, 3, 4, 5, 8, 9, 10, 11, 6, 7)
    )
    assert len(full) == 12
    assert [r.total_reclaimed_kb for r in full.rows] == [
        0, 0, 0, 0, 200, 200, 200, 200, 800, 800, 1_100, 1_100,
    ]
    assert full.high_kb == (0, 1_000, 1_600)
    assert full.zram_limit_kb == (0, 1_000)
    assert full.compress_ms_per_mb == (0.0, 5.12)

    # 8) filter_grid 之后 top_grid：先 OR 留行 6 / 7 / 10 / 11，再按 compress_ms 降序取前 2 → 行 7 / 行 11
    or_sub = mq.filter_grid(
        {"any": [("compress_ms", ">=", 3.0), ("total_reclaimed_kb", ">=", 800)]}
    )
    assert tuple(id(r) for r in or_sub.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    chained = or_sub.top_grid("compress_ms", 2, maximize=True)
    assert isinstance(chained, MemcgCostBenefitReport) and chained is not or_sub
    assert tuple(id(r) for r in chained.rows) == (id(R[7]), id(R[11]))
    assert tuple(id(pt) for pt in chained.grid.points) == (id(GP[7]), id(GP[11]))
    assert chained.high_kb == (1_000, 1_600)
    assert chained.zram_limit_kb == (1_000,)
    assert chained.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in chained.rows] == [4.5, 3.0]
    assert [r.free_floor_kb for r in chained.rows] == [3_350, 3_200]

    # 9) 报错：未知指标 / n / maximize / metric
    assert (
        _val_err(lambda: mq.top_grid("bogus", 1)) == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: mq.top_grid("group.bg.high_kb", 1))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert _val_err(lambda: mq.top_grid("compress_ms", 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert _val_err(lambda: mq.top_grid("compress_ms", True)) == "n 必须是 >= 1 的整数，得到 True"
    assert (
        _val_err(lambda: mq.top_grid("compress_ms", 1, maximize=1))
        == "maximize 必须是 bool，得到 1"
    )
    assert _val_err(lambda: mq.top_grid("", 1)) == "metric 必须是非空字符串，得到 ''"

    # 10) 原报告不被修改
    assert len(mq) == 12
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    assert tuple(id(r) for r in mq.rows) == tuple(id(R[i]) for i in range(12))


# ---------------------------------------------------------------------------
# GC：整机联动两层（memcg_global_whatif / memcg_global_cost_benefit）
# ---------------------------------------------------------------------------


def test_top_grid_on_global_whatif_and_report():
    """走查 GC：整机联动 CP 2×2 网格与 DI 3 行报告 —— top_grid 排序 / 轴收窄 / 报错 / 链式 / 子报告视图。"""
    # ---- 整机联动 what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills 升序前 2：末两点 (850, 0) / (850, 1 000) 并列 1 → min_adj 收窄到 (850,)
    few = res.top_grid("lmkd_kills", 2)
    assert few is not res
    assert tuple(id(p) for p in few.points) == (id(pts[2]), id(pts[3]))
    assert few.axis_names == res.axis_names
    assert few.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert _cp_params(few) == [(850, 0), (850, 1000)]
    assert few.values("lmkd_kills") == [1, 1]
    assert few.values("lmkd_blocked_steps") == [3, 3]

    # 2) lmkd_kills 降序前 2：前两点 (800, 0) / (800, 1 000) 并列 2 → min_adj 收窄到 (800,)
    many = res.top_grid("lmkd_kills", 2, maximize=True)
    assert tuple(id(p) for p in many.points) == (id(pts[0]), id(pts[1]))
    assert many.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1000)}
    assert _cp_params(many) == [(800, 0), (800, 1000)]
    assert many.values("lmkd_kills") == [2, 2]
    assert many.values("lmkd_blocked_steps") == [0, 2]

    # 3) lmkd_blocked_steps 降序前 2：后两点并列 3（保原序）
    blocked = res.top_grid("lmkd_blocked_steps", 2, maximize=True)
    assert tuple(id(p) for p in blocked.points) == (id(pts[2]), id(pts[3]))
    assert blocked.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert blocked.values("lmkd_blocked_steps") == [3, 3]

    # 4) lmkd_blocked_steps 升序前 3：[0, 2, 3] → 前三点，两轴取值都保留
    asc3 = res.top_grid("lmkd_blocked_steps", 3)
    assert tuple(id(p) for p in asc3.points) == (id(pts[0]), id(pts[1]), id(pts[2]))
    assert asc3.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert _cp_params(asc3) == [(800, 0), (800, 1000), (850, 0)]
    assert asc3.values("lmkd_blocked_steps") == [0, 2, 3]

    # 5) n 超过点数：lmkd_kills 升序全量 [1, 1, 2, 2] → 末两点在前、前两点在后
    over = res.top_grid("lmkd_kills", 99)
    assert tuple(id(p) for p in over.points) == (id(pts[2]), id(pts[3]), id(pts[0]), id(pts[1]))
    assert _cp_params(over) == [(850, 0), (850, 1000), (800, 0), (800, 1000)]
    assert over.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert over.values("lmkd_kills") == [1, 1, 2, 2]

    # 6) filter_grid 之后 top_grid：筛掉 first_under_min_step == None 的 (800, 0)，再按 blocked_steps 升序取第 1 → (800, 1 000)
    no_none = res.filter_grid({"not": ("first_under_min_step", "==", None)})
    assert tuple(id(p) for p in no_none.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    chained = no_none.top_grid("lmkd_blocked_steps", 1)
    assert chained is not no_none
    assert tuple(id(p) for p in chained.points) == (id(pts[1]),)
    assert chained.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1000,)}
    assert chained.values("lmkd_blocked_steps") == [2]

    # 7) 报错：None 派生指标 / 未知指标 / n / maximize / metric
    assert (
        _val_err(lambda: res.top_grid("first_under_min_step", 1))
        == "指标 'first_under_min_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: res.top_grid("no_such_metric", 1))
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert _val_err(lambda: res.top_grid("lmkd_kills", 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert _val_err(lambda: res.top_grid("lmkd_kills", True)) == "n 必须是 >= 1 的整数，得到 True"
    assert (
        _val_err(lambda: res.top_grid("lmkd_kills", 1, maximize=0))
        == "maximize 必须是 bool，得到 0"
    )
    assert _val_err(lambda: res.top_grid("", 1)) == "metric 必须是非空字符串，得到 ''"

    # 8) 原网格不被修改
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}

    # ---- 整机联动代价-收益报告：DI 3 行 ----
    rep = _ct_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.grid.values("under_min_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    R = rep.rows
    GP = rep.grid.points

    # 9) lmkd_kills 升序前 2：行 2 (kills 1) → 行 0 / 行 1 并列 2 取先出现的行 0 → [行 2, 行 0]
    few_rep = rep.top_grid("lmkd_kills", 2)
    assert few_rep is not rep
    assert len(few_rep) == 2
    assert tuple(id(r) for r in few_rep.rows) == (id(R[2]), id(R[0]))
    assert tuple(id(pt) for pt in few_rep.grid.points) == (id(GP[2]), id(GP[0]))
    assert few_rep.grid is not rep.grid
    assert [r.lmkd_kill_timeout_ms for r in few_rep.rows] == [2000, 0]
    assert [r.lmkd_kills for r in few_rep.rows] == [1, 2]
    assert few_rep.lmkd_kill_timeout_ms == (0, 2000)
    assert few_rep.low_kb == (500,)
    assert few_rep.protect_low == (True,)
    assert few_rep.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 2000)}
    assert few_rep.grid.values("lmkd_kills") == [1, 2]
    assert few_rep.grid.values("lmkd_blocked_steps") == [3, 0]

    # 10) lmkd_blocked_steps 降序前 2：[0, 2, 3] → 行 2 (3) → 行 1 (2)
    blocked_rep = rep.top_grid("lmkd_blocked_steps", 2, maximize=True)
    assert tuple(id(r) for r in blocked_rep.rows) == (id(R[2]), id(R[1]))
    assert tuple(id(pt) for pt in blocked_rep.grid.points) == (id(GP[2]), id(GP[1]))
    assert [r.lmkd_kill_timeout_ms for r in blocked_rep.rows] == [2000, 1000]
    assert blocked_rep.lmkd_kill_timeout_ms == (1000, 2000)
    assert blocked_rep.low_kb == (500,) and blocked_rep.protect_low == (True,)
    assert blocked_rep.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1000, 2000)}
    assert [r.lmkd_blocked_steps for r in blocked_rep.rows] == [3, 2]
    assert [r.lmkd_kills for r in blocked_rep.rows] == [1, 2]

    # 11) lmkd_kills 降序前 2：行 0 / 行 1 并列 2（保原序）
    top_kills = rep.top_grid("lmkd_kills", 2, maximize=True)
    assert tuple(id(r) for r in top_kills.rows) == (id(R[0]), id(R[1]))
    assert top_kills.lmkd_kill_timeout_ms == (0, 1000)
    assert [r.lmkd_kills for r in top_kills.rows] == [2, 2]

    # 12) lmkd_blocked_kill_timeout 降序前 2：[0, 2, 3] → 行 2 → 行 1
    blk = rep.top_grid("lmkd_blocked_kill_timeout", 2, maximize=True)
    assert tuple(id(r) for r in blk.rows) == (id(R[2]), id(R[1]))
    assert blk.lmkd_kill_timeout_ms == (1000, 2000)
    assert [r.lmkd_blocked_kill_timeout for r in blk.rows] == [3, 2]

    # 13) under_min_steps 升序全量 3 行 = 原顺序；单行子报告上的跨点视图照常可用
    under = rep.top_grid("under_min_steps", 3)
    assert tuple(id(r) for r in under.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert under.lmkd_kill_timeout_ms == (0, 1000, 2000)
    single = rep.top_grid("lmkd_kills", 1)
    assert tuple(id(r) for r in single.rows) == (id(R[2]),)
    assert single.lmkd_kill_timeout_ms == (2000,)
    assert single.low_kb == (500,) and single.protect_low == (True,)
    assert single.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2000,)}
    pids = single.kills_by_pid()
    assert list(pids.keys()) == [101]
    assert pids[101]["kills"] == 1 and pids[101]["ts_ms"] == (0,)

    # 14) filter_grid 之后 top_grid：OR（kills >= 2 或 blocked_steps >= 3）留全部 3 行，再按 blocked_steps 降序取 2
    or_sub = rep.filter_grid(
        {"any": [("lmkd_kills", ">=", 2), ("lmkd_blocked_steps", ">=", 3)]}
    )
    assert tuple(id(r) for r in or_sub.rows) == (id(R[0]), id(R[1]), id(R[2]))
    chained_rep = or_sub.top_grid("lmkd_blocked_steps", 2, maximize=True)
    assert chained_rep is not or_sub
    assert tuple(id(r) for r in chained_rep.rows) == (id(R[2]), id(R[1]))
    assert chained_rep.lmkd_kill_timeout_ms == (1000, 2000)
    assert [r.lmkd_blocked_steps for r in chained_rep.rows] == [3, 2]

    # 15) 报错：未知指标 / 派生指标不在行摘要 / n / maximize / metric
    assert (
        _val_err(lambda: rep.top_grid("bogus", 1))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.top_grid("first_under_min_step", 1))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert _val_err(lambda: rep.top_grid("lmkd_kills", 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert (
        _val_err(lambda: rep.top_grid("lmkd_kills", 1, maximize="yes"))
        == "maximize 必须是 bool，得到 'yes'"
    )
    assert _val_err(lambda: rep.top_grid("", 1)) == "metric 必须是非空字符串，得到 ''"

    # 16) 原报告不被修改
    assert len(rep) == 3
    assert [r.lmkd_kills for r in rep.rows] == [2, 2, 1]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1000, 2000)}
