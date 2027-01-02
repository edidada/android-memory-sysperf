"""`top_grid_multi`（多指标字典序 Top-N）与 `top_grid_by`（按轴分组每组 Top-N）自测（7.46；knowledge/04 第 4.31 节）。

7.44 ~ 7.45 把排序 Top-N 做成了单指标 `top_grid(metric, n, *, maximize=False)`，但两类常见查询仍答不了：
「先看 kills 最少、并列里再看 reclaimed_file_kb 最大」「每个 some_threshold 档各取前 1 名」。7.46 在公共查询层
`whatif_query` 新增纯函数 `check_rank_metrics` / `rank_points_multi` / `top_points_multi` / `top_points_by_group`
（内部共用 `_name_sequence` / `_maximize_names` / `_metric_float`），六个结果类各加两个方法：
`top_grid_multi(metrics, n, *, maximize=())` 与 `top_grid_by(group_by, metric, n, *, maximize=False)`。

走查 GJ ~ GO：
- GJ 纯层：`check_rank_metrics` / `rank_points_multi` / `top_points_multi` / `top_points_by_group` 的入参校验、
  字典序与方向、并列稳定、`None` / 非数值 / `NaN` / 未知指标报错文案与校验顺序、分组展开顺序与空组跳过；
- GK 走查 D 2×2 `lmkd_whatif.WhatIfResult`：`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、
  `backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`；
- GL 走查 O 6 点与走查 P 6 点 `memcg_whatif.MemcgWhatIfResult`：`group.bg.throttled_steps
  [0, 0, 3, 1, 2, 0]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]` 与 `oom_kills_total
  [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375, 3 450,
  3 475, 3 250, 3 375]`；
- GM 走查 G 4 行 `cost_benefit.CostBenefitReport`：`peak_some [23.0, 26.0, 30.0, 33.0]`、
  `backpressure_steps [2, 2, 1, 1]`、`compress_ms` 全 6.0；
- GN 走查 Q 12 行 `memcg_cost_benefit.MemcgCostBenefitReport`：`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、
  `total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`；
- GO 整机联动两层：what-if CP 2×2（`min_adj [800, 850] × kill_timeout_ms [0, 1 000]`，
  `lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）与
  代价-收益报告 DI 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`）。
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
from sysperf.memcg_global_cost_benefit import (
    MemcgGlobalCostBenefitReport,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import MemcgGlobalWhatIfResult, run_memcg_global_grid
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.whatif_query import (
    check_rank_metrics,
    rank_points,
    rank_points_multi,
    top_points_by_group,
    top_points_multi,
)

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
NONE_MSG = "指标 'first_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
NONE_MSG_BY = "指标 'm' 在该点为 None（如无 kill 时 first_kill_step），无法比较"


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_top_n_rank / test_filter_logic_expr 同口径）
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
# GJ：纯层（check_rank_metrics / rank_points_multi / top_points_multi / top_points_by_group）
# ---------------------------------------------------------------------------


def _pure_point(name, **summary):
    return SimpleNamespace(name=name, summary=dict(summary))


def _pure_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _grid_point(name, ga, gb, m):
    return SimpleNamespace(name=name, params={"ga": ga, "gb": gb}, summary={"m": m})


def test_multi_metric_rank_pure_layer():
    """走查 GJ：check_rank_metrics / rank_points_multi / top_points_multi —— 字典序、方向、校验顺序、报错文案。"""
    # ---- 六个模块委托同一份 whatif_query 实现 ----
    assert check_rank_metrics is whatif_query.check_rank_metrics
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        assert mod.top_points_multi is top_points_multi
        assert mod.top_points_by_group is top_points_by_group

    # ---- check_rank_metrics ----
    assert check_rank_metrics(("m", "k")) == ("m", "k")
    assert check_rank_metrics(["k", "m"]) == ("k", "m")
    assert check_rank_metrics(m for m in ["m", "k"]) == ("m", "k")
    assert (
        _val_err(lambda: check_rank_metrics("m"))
        == "metrics 必须是指标名序列（如 ['m']），不能只传一个字符串 'm'"
    )
    assert (
        _val_err(lambda: check_rank_metrics("kills"))
        == "metrics 必须是指标名序列（如 ['kills']），不能只传一个字符串 'kills'"
    )
    assert _val_err(lambda: check_rank_metrics(b"mk")) == "metrics 必须是指标名序列，得到 b'mk'"
    assert (
        _val_err(lambda: check_rank_metrics(bytearray(b"mk")))
        == "metrics 必须是指标名序列，得到 bytearray(b'mk')"
    )
    assert (
        _val_err(lambda: check_rank_metrics({"m": 1}))
        == "metrics 必须是指标名序列，得到 {'m': 1}"
    )
    for bad in (5, None, True):
        assert (
            _val_err(lambda bad=bad: check_rank_metrics(bad))
            == f"metrics 必须是指标名序列，得到 {bad!r}"
        )
    for empty in ([], ()):
        assert _val_err(lambda empty=empty: check_rank_metrics(empty)) == "metrics 不能为空"
    assert (
        _val_err(lambda: check_rank_metrics([""]))
        == "metrics 里的每个指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: check_rank_metrics(["m", 5]))
        == "metrics 里的每个指标名必须是非空字符串，得到 5"
    )
    assert (
        _val_err(lambda: check_rank_metrics(["m", None]))
        == "metrics 里的每个指标名必须是非空字符串，得到 None"
    )
    assert _val_err(lambda: check_rank_metrics(["m", "m"])) == "metrics 不能有重复指标 'm'"
    assert _val_err(lambda: check_rank_metrics(["m", "k", "m"])) == "metrics 不能有重复指标 'm'"

    # ---- rank_points_multi：字典序 + 方向 + 稳定 ----
    a = _pure_point("a", m=2, k=10)
    b = _pure_point("b", m=1, k=30)
    c = _pure_point("c", m=2, k=20)
    d = _pure_point("d", m=3, k=30)
    e = _pure_point("e", m=1, k=30)
    pts = [a, b, c, d, e]
    getter = _pure_getter

    ranked = rank_points_multi(pts, ("m", "k"), metric_value=getter)
    assert [p.name for p, _v in ranked] == ["b", "e", "a", "c", "d"]
    assert [v for _p, v in ranked] == [
        (1.0, 30.0),
        (1.0, 30.0),
        (2.0, 10.0),
        (2.0, 20.0),
        (3.0, 30.0),
    ]
    assert tuple(id(p) for p, _v in ranked) == (id(b), id(e), id(a), id(c), id(d))
    assert all(isinstance(x, float) for _p, vs in ranked for x in vs)

    # maximize=["k"]：先比 m 升序，m 相等再比 k 降序；返回的指标值仍按 metrics 顺序、不取负号
    asc_k = rank_points_multi(pts, ["m", "k"], maximize=["k"], metric_value=getter)
    assert [p.name for p, _v in asc_k] == ["b", "e", "c", "a", "d"]
    assert [v for _p, v in asc_k] == [
        (1.0, 30.0),
        (1.0, 30.0),
        (2.0, 20.0),
        (2.0, 10.0),
        (3.0, 30.0),
    ]
    # maximize 传单个指标名字符串等价于单元素列表
    assert [
        p.name
        for p, _v in rank_points_multi(pts, ("m", "k"), maximize="k", metric_value=getter)
    ] == ["b", "e", "c", "a", "d"]

    # 指标顺序即优先级：("k", "m") 与 ("m", "k") 结果不同；两个都 maximize
    km = rank_points_multi(pts, ["k", "m"], metric_value=getter)
    assert [p.name for p, _v in km] == ["a", "c", "b", "e", "d"]
    assert [v for _p, v in km] == [
        (10.0, 2.0),
        (20.0, 2.0),
        (30.0, 1.0),
        (30.0, 1.0),
        (30.0, 3.0),
    ]
    both_max = rank_points_multi(pts, ["m", "k"], maximize=["m", "k"], metric_value=getter)
    assert [p.name for p, _v in both_max] == ["d", "c", "a", "b", "e"]
    assert [v for _p, v in both_max] == [
        (3.0, 30.0),
        (2.0, 20.0),
        (2.0, 10.0),
        (1.0, 30.0),
        (1.0, 30.0),
    ]

    # 单指标与 rank_points 同序（升 / 降序）
    single_asc = rank_points_multi(pts, ["m"], metric_value=getter)
    old_asc = rank_points(pts, "m", metric_value=getter)
    assert [(p.name, v[0]) for p, v in single_asc] == [(p.name, v) for p, v in old_asc]
    single_desc = rank_points_multi(pts, ["m"], maximize=["m"], metric_value=getter)
    old_desc = rank_points(pts, "m", maximize=True, metric_value=getter)
    assert [(p.name, v[0]) for p, v in single_desc] == [(p.name, v) for p, v in old_desc]

    # 接受生成器 / 元组；不改入参
    gen_ranked = rank_points_multi((p for p in pts), ("m", "k"), metric_value=getter)
    assert [(p.name, v) for p, v in gen_ranked] == [(p.name, v) for p, v in ranked]
    assert rank_points_multi(tuple(pts), ("m", "k"), metric_value=getter) == ranked
    assert [p.name for p in pts] == ["a", "b", "c", "d", "e"]

    # ---- top_points_multi：截断 / n 超过点数 / 单点 ----
    top2 = top_points_multi(pts, ("m", "k"), 2, metric_value=getter)
    assert [(p.name, v) for p, v in top2] == [("b", (1.0, 30.0)), ("e", (1.0, 30.0))]
    assert tuple(id(p) for p, _v in top2) == (id(b), id(e))
    all5 = top_points_multi(pts, ("m", "k"), 99, metric_value=getter)
    assert [(p.name, v) for p, v in all5] == [(p.name, v) for p, v in ranked]
    assert top_points_multi([d], ("m", "k"), 3, metric_value=getter) == [(d, (3.0, 30.0))]
    assert [
        (p.name, v)
        for p, v in top_points_multi(
            pts, ("m", "k"), 2, maximize="k", metric_value=getter
        )
    ] == [("b", (1.0, 30.0)), ("e", (1.0, 30.0))]

    # ---- 校验顺序：metrics → maximize → n → points 非空 → 取值 ----
    assert (
        _val_err(lambda: top_points_multi(pts, "m", 0, maximize=["z"], metric_value=getter))
        == "metrics 必须是指标名序列（如 ['m']），不能只传一个字符串 'm'"
    )
    assert (
        _val_err(
            lambda: top_points_multi([], ("m",), 0, maximize=["z"], metric_value=getter)
        )
        == "maximize 含有不在 metrics 中的指标: 'z'"
    )
    assert (
        _val_err(lambda: top_points_multi([], ("m",), 0, metric_value=getter))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert _val_err(lambda: top_points_multi([], ("m",), 2, metric_value=getter)) == "points 不能为空"
    assert _val_err(lambda: rank_points_multi([], ("m",), metric_value=getter)) == "points 不能为空"
    assert (
        _val_err(
            lambda: top_points_multi(
                [_pure_point("only_m", m=1)], ("m", "k"), 0, metric_value=getter
            )
        )
        == "n 必须是 >= 1 的整数，得到 0"
    )

    # n 非法值
    for bad_n in (0, -1, 1.5, True, False, "2", None):
        assert (
            _val_err(lambda bn=bad_n: top_points_multi(pts, ("m",), bn, metric_value=getter))
            == f"n 必须是 >= 1 的整数，得到 {bad_n!r}"
        )

    # maximize 校验
    for bad_max in (True, False, 5, 1.5, None, b"m", bytearray(b"m"), {"m": 1}):
        assert (
            _val_err(
                lambda bm=bad_max: top_points_multi(
                    pts, ("m",), 1, maximize=bm, metric_value=getter
                )
            )
            == f"maximize 必须是指标名序列或单个指标名，得到 {bad_max!r}"
        )
        assert (
            _val_err(
                lambda bm=bad_max: rank_points_multi(
                    pts, ("m",), maximize=bm, metric_value=getter
                )
            )
            == f"maximize 必须是指标名序列或单个指标名，得到 {bad_max!r}"
        )
    assert (
        _val_err(
            lambda: top_points_multi(pts, ("m",), 1, maximize=[5], metric_value=getter)
        )
        == "maximize 里的每个指标名必须是非空字符串，得到 5"
    )
    assert (
        _val_err(
            lambda: top_points_multi(pts, ("m",), 1, maximize=[""], metric_value=getter)
        )
        == "maximize 里的每个指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(
            lambda: top_points_multi(
                pts, ("m", "k"), 1, maximize=["k", "zz"], metric_value=getter
            )
        )
        == "maximize 含有不在 metrics 中的指标: 'zz'"
    )
    assert (
        _val_err(
            lambda: top_points_multi(pts, ("m",), 1, maximize="k", metric_value=getter)
        )
        == "maximize 含有不在 metrics 中的指标: 'k'"
    )
    assert (
        _val_err(
            lambda: top_points_multi(pts, ("m",), 1, maximize=["z", "a"], metric_value=getter)
        )
        == "maximize 含有不在 metrics 中的指标: 'a'"
    )

    # ---- 取值报错：None / NaN / 非数值 / 未知指标（按 metrics 顺序逐个取值） ----
    nan_pt = _pure_point("nan", m=float("nan"), k=1)
    none_pt = _pure_point("none", m=None, k=1)
    str_pt = _pure_point("str", m="x", k=1)
    bool_pt = _pure_point("bool", m=True, k=1)
    list_pt = _pure_point("list", m=[1], k=1)
    assert _val_err(lambda: rank_points_multi([none_pt], ("m",), metric_value=getter)) == NONE_MSG_BY
    assert (
        _val_err(lambda: top_points_multi([none_pt], ("m",), 1, metric_value=getter))
        == NONE_MSG_BY
    )
    assert (
        _val_err(
            lambda: top_points_multi([none_pt], ("m",), 1, maximize="m", metric_value=getter)
        )
        == NONE_MSG_BY
    )
    assert (
        _val_err(lambda: rank_points_multi([nan_pt], ("m",), metric_value=getter))
        == "指标 'm' 在该点为 NaN，无法排序"
    )
    assert (
        _val_err(
            lambda: top_points_multi([nan_pt], ("m",), 1, maximize="m", metric_value=getter)
        )
        == "指标 'm' 在该点为 NaN，无法排序"
    )
    for bad_pt in (str_pt, bool_pt, list_pt):
        bad_val = bad_pt.summary["m"]
        assert (
            _val_err(lambda bp=bad_pt: rank_points_multi([bp], ("m",), metric_value=getter))
            == f"指标 'm' 不是数值: {bad_val!r}"
        )
        assert (
            _val_err(
                lambda bp=bad_pt: top_points_multi(
                    [bp], ("m",), 1, maximize="m", metric_value=getter
                )
            )
            == f"指标 'm' 不是数值: {bad_val!r}"
        )
    mixed = _pure_point("mixed", m="x", k="y")
    assert (
        _val_err(lambda: rank_points_multi([mixed], ("m", "k"), metric_value=getter))
        == "指标 'm' 不是数值: 'x'"
    )
    assert (
        _val_err(lambda: rank_points_multi([mixed], ("k", "m"), metric_value=getter))
        == "指标 'k' 不是数值: 'y'"
    )
    with pytest.raises(ValueError, match="未知指标 'k'"):
        rank_points_multi([_pure_point("only_m", m=1)], ("m", "k"), metric_value=getter)
    with pytest.raises(ValueError, match="未知指标 'k'"):
        top_points_multi([_pure_point("only_m", m=1)], ("m", "k"), 1, metric_value=getter)


def test_top_points_by_group_pure_layer():
    """走查 GJ（续）：top_points_by_group —— 分组展开顺序、空组跳过、稳定排序、校验顺序与报错文案。"""

    def canon(axis):
        aliases = {"A": "ga", "B": "gb", "ga": "ga", "gb": "gb"}
        if axis not in aliases:
            raise ValueError(f"无法识别的轴名 {axis!r}（可用: ga, gb）")
        return aliases[axis]

    axis_values = {"ga": (1, 2), "gb": ("x", "y", "z")}
    g1x = _grid_point("g1x", 1, "x", 5)
    g1y = _grid_point("g1y", 1, "y", 3)
    g1z = _grid_point("g1z", 1, "z", 4)
    g2x = _grid_point("g2x", 2, "x", 2)
    g2y = _grid_point("g2y", 2, "y", 2)
    g2z = _grid_point("g2z", 2, "z", 7)
    gpts = [g1x, g1y, g1z, g2x, g2y, g2z]
    getter = _pure_getter

    def by_group(points, metric, n, group_by, *, maximize=False, av=None):
        return top_points_by_group(
            points,
            metric,
            n,
            group_by,
            axis_names=("ga", "gb"),
            axis_values=axis_values if av is None else av,
            canonicalize=canon,
            maximize=maximize,
            metric_value=getter,
        )

    # 1) 按 ga 分组、m 升序、每组取 2：组按 axis_values 顺序展开（ga=1 在前），组内并列保原序
    res = by_group(gpts, "m", 2, ["ga"])
    assert [(p.name, v) for p, v in res] == [
        ("g1y", 3.0),
        ("g1z", 4.0),
        ("g2x", 2.0),
        ("g2y", 2.0),
    ]
    assert tuple(id(p) for p, _v in res) == (id(g1y), id(g1z), id(g2x), id(g2y))
    assert all(isinstance(v, float) for _p, v in res)

    # 2) 按 gb 分组、m 降序、每组取 1：每组各出 1 个（gb 顺序 x → y → z）
    res = by_group(gpts, "m", 1, ["gb"], maximize=True)
    assert [(p.name, v) for p, v in res] == [("g1x", 5.0), ("g1y", 3.0), ("g2z", 7.0)]

    # 3) 多轴分组：group_by 给出的轴顺序就是嵌套顺序（第 1 个最外层）
    res = by_group(gpts, "m", 1, ["B", "A"])
    assert [p.name for p, _v in res] == ["g1x", "g2x", "g1y", "g2y", "g1z", "g2z"]
    assert [v for _p, v in res] == [5.0, 2.0, 3.0, 2.0, 4.0, 7.0]
    res = by_group(gpts, "m", 1, ["A", "B"])
    assert [p.name for p, _v in res] == ["g1x", "g1y", "g1z", "g2x", "g2y", "g2z"]
    assert [v for _p, v in res] == [5.0, 3.0, 4.0, 2.0, 2.0, 7.0]

    # 4) 别名等同于规范名；n 大于组内点数 → 组内全排序
    assert [(p.name, v) for p, v in by_group(gpts, "m", 2, ["A"])] == [
        (p.name, v) for p, v in by_group(gpts, "m", 2, ["ga"])
    ]
    res = by_group(gpts, "m", 10, ["ga"])
    assert [(p.name, v) for p, v in res] == [
        ("g1y", 3.0),
        ("g1z", 4.0),
        ("g1x", 5.0),
        ("g2x", 2.0),
        ("g2y", 2.0),
        ("g2z", 7.0),
    ]

    # 5) 每组取 2 + 降序：ga=1 组 [g1x 5, g1z 4]；ga=2 组 [g2z 7, g2x 2]（2 并列取先出现的 g2x）
    res = by_group(gpts, "m", 2, ["ga"], maximize=True)
    assert [(p.name, v) for p, v in res] == [
        ("g1x", 5.0),
        ("g1z", 4.0),
        ("g2z", 7.0),
        ("g2x", 2.0),
    ]

    # 6) 没有点的组跳过：(ga=2, gb="y") 组空
    subset = [g1x, g1y, g1z, g2x, g2z]
    res = by_group(subset, "m", 1, ["ga", "gb"])
    assert [p.name for p, _v in res] == ["g1x", "g1y", "g1z", "g2x", "g2z"]

    # 7) 只读：入参顺序与 axis_values 不被修改
    assert [p.name for p in gpts] == ["g1x", "g1y", "g1z", "g2x", "g2y", "g2z"]
    assert axis_values == {"ga": (1, 2), "gb": ("x", "y", "z")}

    # 8) 校验顺序：metric → maximize → n → group_by → points
    assert (
        _val_err(lambda: by_group(gpts, "", 0, "ga", maximize="yes"))
        == "metric 必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: by_group(gpts, "m", 0, "ga", maximize="yes"))
        == "maximize 必须是 bool，得到 'yes'"
    )
    assert _val_err(lambda: by_group(gpts, "m", 0, "ga")) == "n 必须是 >= 1 的整数，得到 0"
    assert (
        _val_err(lambda: by_group(gpts, "m", True, ["ga"]))
        == "n 必须是 >= 1 的整数，得到 True"
    )
    assert _val_err(lambda: by_group(gpts, "m", 1, [])) == "group_by 不能为空"
    assert _val_err(lambda: by_group([], "m", 1, [])) == "group_by 不能为空"
    assert _val_err(lambda: by_group([], "m", 1, ["ga"])) == "points 不能为空"

    # group_by 入参校验
    for bad_group, msg in (
        ("ga", "group_by 必须是轴名序列（如 ['ga']），不能只传一个字符串 'ga'"),
        (b"ga", "group_by 必须是轴名序列，得到 b'ga'"),
        ({"ga": 1}, "group_by 必须是轴名序列，得到 {'ga': 1}"),
        (5, "group_by 必须是轴名序列，得到 5"),
        (None, "group_by 必须是轴名序列，得到 None"),
        ([""], "group_by 里的每个轴名必须是非空字符串，得到 ''"),
        (["ga", 5], "group_by 里的每个轴名必须是非空字符串，得到 5"),
        (["gc"], "无法识别的轴名 'gc'（可用: ga, gb）"),
        (["ga", "ga"], "group_by 需要 2 个不同的轴（'ga' 重复）"),
        (["A", "ga"], "group_by 需要 2 个不同的轴（'ga' 重复）"),
        (["ga", "A"], "group_by 需要 2 个不同的轴（'A' 重复）"),
    ):
        assert _val_err(lambda bg=bad_group: by_group(gpts, "m", 1, bg)) == msg

    # group_by 校验在取指标值之前：轴错时报轴错而不是指标错
    assert (
        _val_err(lambda: by_group(gpts, "zzz", 1, ["gc"]))
        == "无法识别的轴名 'gc'（可用: ga, gb）"
    )
    with pytest.raises(ValueError, match="未知指标 'zzz'"):
        by_group(gpts, "zzz", 1, ["ga"])

    # 指标值报错与 rank_points 逐字一致
    assert (
        _val_err(lambda: by_group([_grid_point("n1", 1, "x", None)], "m", 1, ["ga"]))
        == NONE_MSG_BY
    )
    assert (
        _val_err(
            lambda: by_group([_grid_point("n2", 1, "x", float("nan"))], "m", 1, ["gb"])
        )
        == "指标 'm' 在该点为 NaN，无法排序"
    )
    for bad_val in ("x", True, [1]):
        assert (
            _val_err(
                lambda bv=bad_val: by_group([_grid_point("bad", 1, "x", bv)], "m", 1, ["ga"])
            )
            == f"指标 'm' 不是数值: {bad_val!r}"
        )


# ---------------------------------------------------------------------------
# GK：走查 D 2×2 网格（lmkd_whatif）
# ---------------------------------------------------------------------------


def test_top_grid_multi_and_by_on_walkthrough_d_lmkd():
    """走查 GK：走查 D 4 点网格 —— top_grid_multi / top_grid_by 的字典序、分组、轴收窄与报错。"""
    grid = _walk_d_grid()
    assert len(grid) == 4
    assert grid.axis_names == (SOME, THRASH)
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    assert grid.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = grid.points
    all_axes = {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    # ---- top_grid_multi ----
    # 1) (kills, reclaimed_file_kb) 升序取 2：kills=0 里 reclaimed 600 的 P1 先、800 的 P2（与 P3 并列取先）次之
    sub = grid.top_grid_multi(("kills", "reclaimed_file_kb"), 2)
    assert isinstance(sub, WhatIfResult) and sub is not grid
    assert tuple(id(p) for p in sub.points) == (id(p1), id(p2))
    assert sub.axis_names == grid.axis_names
    assert sub.axis_values == all_axes
    assert sub.values("kills") == [0, 0]
    assert sub.values("reclaimed_file_kb") == [600, 800]
    assert len(sub) == 2

    # 2) maximize 放到第二个指标：reclaimed 大者优先 → P2 / P3（kills 都 0、reclaimed 都 800，保原序）
    big = grid.top_grid_multi(["kills", "reclaimed_file_kb"], 2, maximize=["reclaimed_file_kb"])
    assert big is not grid and big is not sub
    assert tuple(id(p) for p in big.points) == (id(p2), id(p3))
    assert big.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert big.values("kills") == [0, 0]
    assert big.values("reclaimed_file_kb") == [800, 800]
    # maximize 传单个字符串与单元素列表等价
    assert tuple(
        id(p)
        for p in grid.top_grid_multi(
            ("kills", "reclaimed_file_kb"), 2, maximize="reclaimed_file_kb"
        ).points
    ) == (id(p2), id(p3))

    # 3) 换指标顺序即换优先级：(reclaimed_file_kb, kills) 升序全量 → P1 (600, 0) → P0 (600, 1) → P2 / P3 (800, 0)
    asc = grid.top_grid_multi(("reclaimed_file_kb", "kills"), 4)
    assert tuple(id(p) for p in asc.points) == (id(p1), id(p0), id(p2), id(p3))
    assert asc.axis_values == all_axes
    assert asc.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert asc.values("kills") == [0, 1, 0, 0]

    # 4) (kills, backpressure_steps) 升序取 1：kills=0 且无节流的 P1，两轴收窄成单值
    quiet = grid.top_grid_multi(("kills", "backpressure_steps"), 1)
    assert tuple(id(p) for p in quiet.points) == (id(p1),)
    assert quiet.axis_values == {SOME: (40.0,), THRASH: (300.0,)}
    assert quiet.values("backpressure_steps") == [0]

    # 5) maximize 施加在第 1 个指标：kills 降序 → P0 (1) 第一，其次 kills=0 里 reclaimed 最小的 P1
    top_kill = grid.top_grid_multi(("kills", "reclaimed_file_kb"), 2, maximize="kills")
    assert tuple(id(p) for p in top_kill.points) == (id(p0), id(p1))
    assert top_kill.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert top_kill.values("kills") == [1, 0]
    assert top_kill.values("reclaimed_file_kb") == [600, 600]

    # 6) 单指标与 top_grid 同序（升 / 降序）
    assert tuple(id(p) for p in grid.top_grid_multi(("kills",), 3).points) == tuple(
        id(p) for p in grid.top_grid("kills", 3).points
    )
    assert tuple(
        id(p)
        for p in grid.top_grid_multi(
            ("reclaimed_file_kb",), 3, maximize=("reclaimed_file_kb",)
        ).points
    ) == tuple(id(p) for p in grid.top_grid("reclaimed_file_kb", 3, maximize=True).points)

    # 7) 报错：metrics / maximize / n / 未知指标 / None 指标（校验顺序 metrics → maximize → n）
    assert (
        _val_err(lambda: grid.top_grid_multi("kills", 2))
        == "metrics 必须是指标名序列（如 ['kills']），不能只传一个字符串 'kills'"
    )
    assert _val_err(lambda: grid.top_grid_multi((), 2)) == "metrics 不能为空"
    assert (
        _val_err(lambda: grid.top_grid_multi(("kills", "kills"), 2))
        == "metrics 不能有重复指标 'kills'"
    )
    assert (
        _val_err(lambda: grid.top_grid_multi(("kills",), 2, maximize=True))
        == "maximize 必须是指标名序列或单个指标名，得到 True"
    )
    assert (
        _val_err(lambda: grid.top_grid_multi(("kills",), 2, maximize=["reclaimed_file_kb"]))
        == "maximize 含有不在 metrics 中的指标: 'reclaimed_file_kb'"
    )
    assert (
        _val_err(lambda: grid.top_grid_multi(("kills",), 0, maximize=["reclaimed_file_kb"]))
        == "maximize 含有不在 metrics 中的指标: 'reclaimed_file_kb'"
    )
    assert _val_err(lambda: grid.top_grid_multi(("kills",), 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert (
        _val_err(lambda: grid.top_grid_multi(("kills",), True))
        == "n 必须是 >= 1 的整数，得到 True"
    )
    assert (
        _val_err(lambda: grid.top_grid_multi(("bogus",), 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert (
        _val_err(lambda: grid.top_grid_multi(("kills", "bogus"), 1))
        == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert (
        _val_err(lambda: grid.top_grid_multi(("first_kill_step",), 1)) == NONE_MSG
    )

    # ---- top_grid_by ----
    # 8) 按 some_threshold 分组、kills 升序每组取 1：some=40 组 P1（0 < P0 的 1）→ some=6 组 P2（与 P3 并列取先）
    by_some = grid.top_grid_by(["backpressure.some_threshold"], "kills", 1)
    assert isinstance(by_some, WhatIfResult) and by_some is not grid
    assert tuple(id(p) for p in by_some.points) == (id(p1), id(p2))
    assert by_some.axis_names == grid.axis_names
    assert by_some.axis_values == all_axes
    assert by_some.values("kills") == [0, 0]

    # 9) 按 thrashing_limit 分组、reclaimed_file_kb 降序每组取 1：thrash=50 组 P2 (800) → thrash=300 组 P3 (800)
    by_thrash = grid.top_grid_by(["lmkd.thrashing_limit"], "reclaimed_file_kb", 1, maximize=True)
    assert tuple(id(p) for p in by_thrash.points) == (id(p2), id(p3))
    assert by_thrash.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert by_thrash.values("reclaimed_file_kb") == [800, 800]
    # 属性别名 ro.lmk.thrashing_limit 与规范名同组
    assert tuple(
        id(p)
        for p in grid.top_grid_by(
            ["ro.lmk.thrashing_limit"], "reclaimed_file_kb", 1, maximize=True
        ).points
    ) == (id(p2), id(p3))

    # 10) 按 thrash 分组、kills 升序每组取 1：thrash=50 组 P2（0）→ thrash=300 组 P1（与 P3 并列取先）
    by_thrash_kills = grid.top_grid_by(["ro.lmk.thrashing_limit"], "kills", 1)
    assert tuple(id(p) for p in by_thrash_kills.points) == (id(p2), id(p1))
    assert by_thrash_kills.axis_values == all_axes
    assert by_thrash_kills.values("kills") == [0, 0]

    # 11) 两轴分组 = 每组一个点 → 按轴顺序笛卡尔展开（some 最外层）回到原网格顺序
    two = grid.top_grid_by([SOME, THRASH], "kills", 1)
    assert tuple(id(p) for p in two.points) == (id(p0), id(p1), id(p2), id(p3))
    assert two.axis_values == all_axes
    assert two.values("kills") == [1, 0, 0, 0]

    # 12) n 大于组内点数 → 组内全排序：some=40 组 [P1 (0), P0 (1)]；some=6 组 [P2, P3]（并列保原序）
    wide = grid.top_grid_by([SOME], "kills", 5)
    assert tuple(id(p) for p in wide.points) == (id(p1), id(p0), id(p2), id(p3))
    assert wide.axis_values == all_axes
    assert wide.values("kills") == [0, 1, 0, 0]
    assert wide.values("first_kill_step") == [None, 2, None, None]

    # 13) 按 some 分组、backpressure_steps 降序每组取 1：两组内都并列（0/0 与 2/2）→ 各取先出现的 P0 / P2
    bp = grid.top_grid_by([SOME], "backpressure_steps", 1, maximize=True)
    assert tuple(id(p) for p in bp.points) == (id(p0), id(p2))
    assert bp.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0,)}
    assert bp.values("backpressure_steps") == [0, 2]

    # 14) 报错：metric / maximize / n / group_by / 未知轴 / 重复 / None 指标
    assert _val_err(lambda: grid.top_grid_by([SOME], "", 1)) == "metric 必须是非空字符串，得到 ''"
    assert (
        _val_err(lambda: grid.top_grid_by([SOME], "kills", 1, maximize="yes"))
        == "maximize 必须是 bool，得到 'yes'"
    )
    assert (
        _val_err(lambda: grid.top_grid_by([SOME], "kills", 1, maximize=1))
        == "maximize 必须是 bool，得到 1"
    )
    assert _val_err(lambda: grid.top_grid_by([SOME], "kills", 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert (
        _val_err(lambda: grid.top_grid_by("backpressure.some_threshold", "kills", 1))
        == "group_by 必须是轴名序列（如 ['backpressure.some_threshold']），不能只传一个字符串 'backpressure.some_threshold'"
    )
    assert _val_err(lambda: grid.top_grid_by([], "kills", 1)) == "group_by 不能为空"
    assert (
        _val_err(lambda: grid.top_grid_by([""], "kills", 1))
        == "group_by 里的每个轴名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: grid.top_grid_by(["sim.zram_limit_kb"], "kills", 1))
        == "未知轴 'sim.zram_limit_kb'（本网格的轴: backpressure.some_threshold, lmkd.thrashing_limit）"
    )
    assert _val_err(lambda: grid.top_grid_by(["bogus"], "kills", 1)).startswith(
        "无法识别的轴名 'bogus'"
    )
    assert (
        _val_err(
            lambda: grid.top_grid_by(
                ["lmkd.thrashing_limit", "ro.lmk.thrashing_limit"], "kills", 1
            )
        )
        == "group_by 需要 2 个不同的轴（'ro.lmk.thrashing_limit' 重复）"
    )
    assert (
        _val_err(lambda: grid.top_grid_by([SOME], "first_kill_step", 1)) == NONE_MSG
    )
    # group_by 校验在取指标值之前：轴错时报轴错而不是指标错
    assert (
        _val_err(lambda: grid.top_grid_by(["sim.zram_limit_kb"], "bogus", 1))
        == "未知轴 'sim.zram_limit_kb'（本网格的轴: backpressure.some_threshold, lmkd.thrashing_limit）"
    )
    # metric 校验在 group_by 之前
    assert (
        _val_err(lambda: grid.top_grid_by(["sim.zram_limit_kb"], "", 1))
        == "metric 必须是非空字符串，得到 ''"
    )

    # 15) 原结果不被修改
    assert len(grid) == 4
    assert grid.axis_values == all_axes
    assert tuple(id(p) for p in grid.points) == (id(p0), id(p1), id(p2), id(p3))


# ---------------------------------------------------------------------------
# GL：走查 O / P 网格（memcg_whatif）
# ---------------------------------------------------------------------------


def test_top_grid_multi_and_by_on_walkthrough_o_and_p_memcg():
    """走查 GL：走查 O 6 点与走查 P 6 点 —— memcg_whatif 上的多指标 Top-N 与分组 Top-N。"""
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
    o_axes = {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}

    # 1) 按 high_kb 分组、free_kb 降序每组取 1：high=0 组 O0/O1 并列 2 700 取先 O0 → high=1000 组 O3 → high=1600 组 O5
    by_high = o.top_grid_by(["group.bg.high_kb"], "free_kb", 1, maximize=True)
    assert isinstance(by_high, MemcgWhatIfResult) and by_high is not o
    assert tuple(id(p) for p in by_high.points) == (id(o0), id(o3), id(o5))
    assert by_high.axis_names == o.axis_names
    assert by_high.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert by_high.values("free_kb") == [2_700, 3_350, 3_200]

    # 2) 按 zram_limit_kb 分组、throttled_steps 升序每组取 1：zram=0 组 O0（0）→ zram=1000 组 O1（0，与 O5 并列取先）
    by_zram = o.top_grid_by(["memcg.zram_limit_kb"], "group.bg.throttled_steps", 1)
    assert tuple(id(p) for p in by_zram.points) == (id(o0), id(o1))
    assert by_zram.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
    assert by_zram.values("group.bg.throttled_steps") == [0, 0]

    # 3) 两轴分组 = 每组一个点 → 按轴顺序笛卡尔展开回到原网格顺序
    two = o.top_grid_by([BG_HIGH, ZRAM], "free_kb", 1, maximize=True)
    assert tuple(id(p) for p in two.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    assert two.axis_values == o_axes
    assert two.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # 4) n=2 按 high_kb 分组、free_kb 降序：high=0 [O0, O1] → high=1000 [O3, O2] → high=1600 [O5, O4]
    top2_each = o.top_grid_by(["group.bg.high_kb"], "free_kb", 2, maximize=True)
    assert tuple(id(p) for p in top2_each.points) == (
        id(o0),
        id(o1),
        id(o3),
        id(o2),
        id(o5),
        id(o4),
    )
    assert top2_each.axis_values == o_axes
    assert top2_each.values("free_kb") == [2_700, 2_700, 3_350, 2_900, 3_200, 2_900]

    # 5) 多指标：(throttled_steps, free_kb) 升序、free_kb 降序取 2 → throttled=0 组里 free 最大的 O5 (3 200) → O0 (2 700)
    multi_o = o.top_grid_multi(("group.bg.throttled_steps", "free_kb"), 2, maximize=("free_kb",))
    assert tuple(id(p) for p in multi_o.points) == (id(o5), id(o0))
    assert multi_o.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert multi_o.values("group.bg.throttled_steps") == [0, 0]
    assert multi_o.values("free_kb") == [3_200, 2_700]

    # 6) 单指标与 top_grid 同序：(throttled_steps) 升序取 3 → O0 / O1 / O5（并列 0 保原序）
    assert tuple(
        id(p) for p in o.top_grid_multi(("group.bg.throttled_steps",), 3).points
    ) == tuple(id(p) for p in o.top_grid("group.bg.throttled_steps", 3).points)
    assert tuple(
        id(p) for p in o.top_grid_multi(("group.bg.throttled_steps",), 3).points
    ) == (id(o0), id(o1), id(o5))

    # 7) 报错：未知指标 / None 指标 / 轴错 / group_by 入参
    assert (
        _val_err(lambda: o.top_grid_multi(("bogus",), 1))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert (
        _val_err(lambda: o.top_grid_multi(("first_oom_kill_step", "free_kb"), 1))
        == "指标 'first_oom_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: o.top_grid_by(["memcg.kill_adj"], "free_kb", 1))
        == "未知轴 'memcg.kill_adj'（本网格的轴: group.bg.high_kb, memcg.zram_limit_kb）"
    )
    assert _val_err(lambda: o.top_grid_by(["oswap.zram_limit_kb"], "free_kb", 1)).startswith(
        "无法识别的轴名 'oswap.zram_limit_kb'"
    )
    assert (
        _val_err(lambda: o.top_grid_by([BG_HIGH, "group.bg.high_kb"], "free_kb", 1))
        == "group_by 需要 2 个不同的轴（'group.bg.high_kb' 重复）"
    )
    assert (
        _val_err(lambda: o.top_grid_by("group.bg.high_kb", "free_kb", 1))
        == "group_by 必须是轴名序列（如 ['group.bg.high_kb']），不能只传一个字符串 'group.bg.high_kb'"
    )
    assert (
        _val_err(lambda: o.top_grid_by(["group.bg.high_kb"], "first_oom_kill_step", 1))
        == "指标 'first_oom_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert _val_err(lambda: o.top_grid_by([BG_HIGH], "", 1)) == "metric 必须是非空字符串，得到 ''"
    assert (
        _val_err(lambda: o.top_grid_by([BG_HIGH], "free_kb", 1, maximize=2))
        == "maximize 必须是 bool，得到 2"
    )
    assert (
        _val_err(lambda: o.top_grid_by([BG_HIGH], "free_kb", 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    # 原结果不被修改
    assert len(o) == 6
    assert o.axis_values == o_axes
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
    p_axes = {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}

    # 8) 按 max_kb 分组、free_kb 降序每组取 1：max=0 → P1；max=1300 → P3；max=1600 → P5（CR 全为 4.0）
    by_max = p.top_grid_by(["group.app.max_kb"], "free_kb", 1, maximize=True)
    assert tuple(id(pt) for pt in by_max.points) == (id(p1), id(p3), id(p5))
    assert by_max.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (4.0,)}
    assert by_max.values("free_kb") == [3_375, 3_475, 3_375]

    # 9) 按 compress_ratio 分组、free_kb 升序每组取 2：
    #    CR=2.0 组 [P0 3250, P4 3250, P2 3450] → P0 / P4；CR=4.0 组 [P1 3375, P5 3375, P3 3475] → P1 / P5
    by_cr = p.top_grid_by([CR], "free_kb", 2)
    assert tuple(id(pt) for pt in by_cr.points) == (id(p0), id(p4), id(p1), id(p5))
    assert by_cr.axis_values == {APP_MAX: (0, 1_600), CR: (2.0, 4.0)}
    assert by_cr.values("free_kb") == [3_250, 3_250, 3_375, 3_375]

    # 10) 按 max_kb 分组、oom_kills_total 升序每组取 1：max=0 组 P0（0，与 P1 并列取先）→ P2（1）→ P4（0）
    by_max_oom = p.top_grid_by([APP_MAX], "oom_kills_total", 1)
    assert tuple(id(pt) for pt in by_max_oom.points) == (id(p0), id(p2), id(p4))
    assert by_max_oom.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0,)}
    assert by_max_oom.values("oom_kills_total") == [0, 1, 0]

    # 11) 多指标：(oom_kills_total, free_kb) 升序取 3 → oom=0 组里 free 最低的 P0 / P4 / P1
    multi_p = p.top_grid_multi(("oom_kills_total", "free_kb"), 3)
    assert tuple(id(pt) for pt in multi_p.points) == (id(p0), id(p4), id(p1))
    assert multi_p.axis_values == {APP_MAX: (0, 1_600), CR: (2.0, 4.0)}
    assert multi_p.values("oom_kills_total") == [0, 0, 0]
    assert multi_p.values("free_kb") == [3_250, 3_250, 3_375]

    # 12) 多指标 maximize 只给 free_kb：(oom_kills_total, free_kb) 升序、free_kb 降序取 2 → 仍是 oom=0 组在前、组内 free 大的在先：P1 / P5（并列 3 375 保原序）
    multi_p_desc = p.top_grid_multi(("oom_kills_total", "free_kb"), 2, maximize="free_kb")
    assert tuple(id(pt) for pt in multi_p_desc.points) == (id(p1), id(p5))
    assert multi_p_desc.axis_values == {APP_MAX: (0, 1_600), CR: (4.0,)}
    assert multi_p_desc.values("oom_kills_total") == [0, 0]
    assert multi_p_desc.values("free_kb") == [3_375, 3_375]

    # 13) 全量 6：(oom_kills_total, free_kb) 升序 + free_kb 降序 → oom=0 组 [P1, P5, P0, P4] 在前、oom=1 组 [P3, P2] 在后
    all6 = p.top_grid_multi(("oom_kills_total", "free_kb"), 6, maximize="free_kb")
    assert tuple(id(pt) for pt in all6.points) == (
        id(p1),
        id(p5),
        id(p0),
        id(p4),
        id(p3),
        id(p2),
    )
    assert all6.axis_values == p_axes
    assert all6.values("oom_kills_total") == [0, 0, 0, 0, 1, 1]
    assert all6.values("free_kb") == [3_375, 3_375, 3_250, 3_250, 3_475, 3_450]

    # 14) 单指标与 top_grid 同序
    assert tuple(id(pt) for pt in p.top_grid_multi(("free_kb",), 2).points) == tuple(
        id(pt) for pt in p.top_grid("free_kb", 2).points
    )

    # 15) 报错：未知指标 / None 指标 / 轴错 / group_by 入参
    assert (
        _val_err(lambda: p.top_grid_multi(("bogus",), 1))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert (
        _val_err(lambda: p.top_grid_multi(("first_oom_kill_step",), 1))
        == "指标 'first_oom_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: p.top_grid_by([APP_MAX], "first_oom_kill_step", 1))
        == "指标 'first_oom_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: p.top_grid_by(["group.bg.high_kb"], "free_kb", 1))
        == "未知轴 'group.bg.high_kb'（本网格的轴: group.app.max_kb, memcg.compress_ratio）"
    )
    assert _val_err(lambda: p.top_grid_by(["bogus"], "free_kb", 1)).startswith(
        "无法识别的轴名 'bogus'"
    )
    assert _val_err(lambda: p.top_grid_multi(("free_kb", "free_kb"), 1)) == "metrics 不能有重复指标 'free_kb'"
    assert (
        _val_err(lambda: p.top_grid_multi(("free_kb",), 1, maximize="oom_kills_total"))
        == "maximize 含有不在 metrics 中的指标: 'oom_kills_total'"
    )
    # 原结果不被修改
    assert len(p) == 6
    assert p.axis_values == p_axes
    assert tuple(id(pt) for pt in p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))


# ---------------------------------------------------------------------------
# GM：走查 G 4 行代价-收益报告（cost_benefit）
# ---------------------------------------------------------------------------


def test_top_grid_multi_and_by_on_cost_benefit_report_walkthrough_g():
    """走查 GM：走查 G 4 行报告 —— 多指标 Top-N、按轴分组每组 Top-N、轴元组收窄与报错。"""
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

    # ---- top_grid_by ----
    # 1) 按 some_threshold 分组、peak_some 升序每组取 1：some=6 组 A (23) → some=20 组 C (30)，swap 轴收窄到 (0.0,)
    by_some = cb.top_grid_by(["backpressure.some_threshold"], "peak_some", 1)
    assert isinstance(by_some, CostBenefitReport) and by_some is not cb
    assert tuple(id(r) for r in by_some.rows) == (id(r0), id(r2))
    assert tuple(id(pt) for pt in by_some.grid.points) == (id(g0), id(g2))
    assert by_some.some_thresholds == (6.0, 20.0)
    assert by_some.swap_cost_some_per_mb == (0.0,)
    assert by_some.grid.axis_values == {SOME: (6.0, 20.0), SWAP_COST_CB: (0.0,)}
    assert [r.peak_some for r in by_some.rows] == [23.0, 30.0]

    # 2) 按 swap_cost 轴分组、backpressure_compress_ms 降序每组取 1：swap=0 组 A (4.0) → swap=2.56 组 B (4.0)
    by_swap = cb.top_grid_by(
        ["swap_cost.swap_cost_some_per_mb"], "backpressure_compress_ms", 1, maximize=True
    )
    assert tuple(id(r) for r in by_swap.rows) == (id(r0), id(r1))
    assert tuple(id(pt) for pt in by_swap.grid.points) == (id(g0), id(g1))
    assert by_swap.some_thresholds == (6.0,)
    assert by_swap.swap_cost_some_per_mb == (0.0, 2.56)
    assert by_swap.grid.axis_values == {SOME: (6.0,), SWAP_COST_CB: (0.0, 2.56)}
    assert [r.backpressure_compress_ms for r in by_swap.rows] == [4.0, 4.0]

    # 3) 两轴分组 = 每组一行 → 按轴顺序（some 最外层）展开回原报告顺序
    two = cb.top_grid_by([SOME, SWAP_COST_CB], "peak_some", 1)
    assert tuple(id(r) for r in two.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert two.some_thresholds == (6.0, 20.0)
    assert two.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in two.rows] == [23.0, 26.0, 30.0, 33.0]

    # 4) n=2 按 some 分组、peak_some 降序：some=6 组 [B (26), A (23)] → some=20 组 [D (33), C (30)]
    desc2 = cb.top_grid_by([SOME], "peak_some", 2, maximize=True)
    assert tuple(id(r) for r in desc2.rows) == (id(r1), id(r0), id(r3), id(r2))
    assert [r.peak_some for r in desc2.rows] == [26.0, 23.0, 33.0, 30.0]
    assert desc2.some_thresholds == (6.0, 20.0)
    assert desc2.swap_cost_some_per_mb == (0.0, 2.56)

    # ---- top_grid_multi ----
    # 5) (backpressure_steps, peak_some) 取 2、backpressure_steps 降序：bp=2 组 [A (23), B (26)] → A / B
    multi_bp = cb.top_grid_multi(
        ("backpressure_steps", "peak_some"), 2, maximize=("backpressure_steps",)
    )
    assert isinstance(multi_bp, CostBenefitReport) and multi_bp is not cb
    assert tuple(id(r) for r in multi_bp.rows) == (id(r0), id(r1))
    assert tuple(id(pt) for pt in multi_bp.grid.points) == (id(g0), id(g1))
    assert multi_bp.some_thresholds == (6.0,)
    assert multi_bp.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in multi_bp.rows] == [23.0, 26.0]

    # 6) 同上取 3、maximize 传单个字符串 → A / B / C
    multi_bp3 = cb.top_grid_multi(["backpressure_steps", "peak_some"], 3, maximize="backpressure_steps")
    assert tuple(id(r) for r in multi_bp3.rows) == (id(r0), id(r1), id(r2))
    assert multi_bp3.some_thresholds == (6.0, 20.0)
    assert multi_bp3.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in multi_bp3.rows] == [23.0, 26.0, 30.0]

    # 7) (compress_ms, peak_some) 升序取 3：compress_ms 全并列 6.0 → 次指标 peak_some 升序 A / B / C
    multi_cm = cb.top_grid_multi(("compress_ms", "peak_some"), 3)
    assert tuple(id(r) for r in multi_cm.rows) == (id(r0), id(r1), id(r2))
    assert tuple(id(pt) for pt in multi_cm.grid.points) == (id(g0), id(g1), id(g2))
    assert [r.peak_some for r in multi_cm.rows] == [23.0, 26.0, 30.0]
    assert multi_cm.some_thresholds == (6.0, 20.0)
    assert multi_cm.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.compress_ms for r in multi_cm.rows] == [6.0, 6.0, 6.0]

    # 8) n 超过行数：(peak_some, backpressure_steps) 升序全量 4 行 = 原顺序 A / B / C / D
    full = cb.top_grid_multi(("peak_some", "backpressure_steps"), 99)
    assert tuple(id(r) for r in full.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert full.some_thresholds == (6.0, 20.0)
    assert full.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in full.rows] == [23.0, 26.0, 30.0, 33.0]

    # 9) 单指标与 top_grid 同序（compress_ms 并列 → 原序；升 / 降序都试）
    assert tuple(
        id(r) for r in cb.top_grid_multi(("compress_ms",), 2).rows
    ) == tuple(id(r) for r in cb.top_grid("compress_ms", 2).rows)
    assert tuple(
        id(r)
        for r in cb.top_grid_multi(("compress_ms",), 2, maximize=("compress_ms",)).rows
    ) == tuple(id(r) for r in cb.top_grid("compress_ms", 2, maximize=True).rows)
    assert tuple(id(r) for r in cb.top_grid_multi(("compress_ms",), 2).rows) == (id(r0), id(r1))

    # 10) 报错：未知指标 / 非数值字段 / metrics 入参 / maximize / group_by / 轴错
    assert (
        _val_err(lambda: cb.top_grid_multi(("bogus",), 1))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: cb.top_grid_multi(("zram_compress_order",), 1))
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(lambda: cb.top_grid_multi("peak_some", 1))
        == "metrics 必须是指标名序列（如 ['peak_some']），不能只传一个字符串 'peak_some'"
    )
    assert _val_err(lambda: cb.top_grid_multi((), 1)) == "metrics 不能为空"
    assert (
        _val_err(lambda: cb.top_grid_multi(("peak_some", "peak_some"), 1))
        == "metrics 不能有重复指标 'peak_some'"
    )
    assert (
        _val_err(lambda: cb.top_grid_multi(("peak_some",), 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert (
        _val_err(lambda: cb.top_grid_multi(("bogus",), 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert (
        _val_err(lambda: cb.top_grid_multi(("peak_some",), 1, maximize=["peak_some", "compress_ms"]))
        == "maximize 含有不在 metrics 中的指标: 'compress_ms'"
    )
    assert (
        _val_err(lambda: cb.top_grid_multi(("peak_some",), 1, maximize=True))
        == "maximize 必须是指标名序列或单个指标名，得到 True"
    )
    axes_txt = ", ".join(cb.grid.axis_names)
    assert (
        _val_err(lambda: cb.top_grid_by("backpressure.some_threshold", "peak_some", 1))
        == "group_by 必须是轴名序列（如 ['backpressure.some_threshold']），不能只传一个字符串 'backpressure.some_threshold'"
    )
    assert _val_err(lambda: cb.top_grid_by([], "peak_some", 1)) == "group_by 不能为空"
    assert (
        _val_err(lambda: cb.top_grid_by(["sim.zram_limit_kb"], "peak_some", 1))
        == f"未知轴 'sim.zram_limit_kb'（本网格的轴: {axes_txt}）"
    )
    assert _val_err(lambda: cb.top_grid_by(["bogus"], "peak_some", 1)).startswith(
        "无法识别的轴名 'bogus'"
    )
    assert (
        _val_err(lambda: cb.top_grid_by([SOME, "backpressure.some_threshold"], "peak_some", 1))
        == "group_by 需要 2 个不同的轴（'backpressure.some_threshold' 重复）"
    )
    assert (
        _val_err(lambda: cb.top_grid_by([SOME], "bogus", 1))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: cb.top_grid_by([SOME], "peak_some", 1, maximize="yes"))
        == "maximize 必须是 bool，得到 'yes'"
    )
    assert (
        _val_err(lambda: cb.top_grid_by([SOME], "peak_some", 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    # 轴错先于指标错
    assert (
        _val_err(lambda: cb.top_grid_by(["sim.zram_limit_kb"], "bogus", 1))
        == f"未知轴 'sim.zram_limit_kb'（本网格的轴: {axes_txt}）"
    )

    # 11) 原报告不被修改
    assert len(cb) == 4
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert tuple(id(r) for r in cb.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert tuple(id(pt) for pt in cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.grid.axis_values == {SOME: (6.0, 20.0), SWAP_COST_CB: (0.0, 2.56)}


# ---------------------------------------------------------------------------
# GN：走查 Q 12 行 cgroup 代价-收益报告（memcg_cost_benefit）
# ---------------------------------------------------------------------------


def test_top_grid_multi_and_by_on_memcg_cost_benefit_report_walkthrough_q():
    """走查 GN：走查 Q 12 行报告 —— 多指标 Top-N、按轴分组每组 Top-N、high_kb 等轴收窄与报错。"""
    mq = _walk_q_report()
    assert len(mq) == 12
    assert isinstance(mq, MemcgCostBenefitReport)
    assert [r.compress_ms for r in mq.rows] == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        4.5,
        0.0,
        0.0,
        0.0,
        3.0,
    ]
    assert [r.free_floor_kb for r in mq.rows] == [
        2_700,
        2_700,
        2_700,
        2_700,
        2_900,
        2_900,
        3_350,
        3_350,
        2_900,
        2_900,
        3_200,
        3_200,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0,
        0,
        0,
        0,
        200,
        200,
        1_100,
        1_100,
        200,
        200,
        800,
        800,
    ]
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    R = mq.rows
    GP = mq.grid.points
    CM_AXIS = "memcg.compress_ms_per_mb"

    # ---- top_grid_by ----
    # 1) 按 high_kb 分组、total_reclaimed_kb 降序每组取 2：
    #    high=0 → R0 / R1（全 0 并列）；high=1000 → R6 / R7（1 100 并列）；high=1600 → R10 / R11（800 并列）
    by_high = mq.top_grid_by(["group.bg.high_kb"], "total_reclaimed_kb", 2, maximize=True)
    assert isinstance(by_high, MemcgCostBenefitReport) and by_high is not mq
    assert tuple(id(r) for r in by_high.rows) == tuple(
        id(R[i]) for i in (0, 1, 6, 7, 10, 11)
    )
    assert tuple(id(pt) for pt in by_high.grid.points) == tuple(
        id(GP[i]) for i in (0, 1, 6, 7, 10, 11)
    )
    assert by_high.high_kb == (0, 1_000, 1_600)
    assert by_high.zram_limit_kb == (0, 1_000)
    assert by_high.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in by_high.rows] == [0, 0, 1_100, 1_100, 800, 800]

    # 2) 按 compress_ms_per_mb 分组、compress_ms 降序每组取 1：
    #    cm=0.0 组全 0 并列取先 R0；cm=5.12 组最大 R7 (4.5)
    by_cm = mq.top_grid_by([CM_AXIS], "compress_ms", 1, maximize=True)
    assert tuple(id(r) for r in by_cm.rows) == (id(R[0]), id(R[7]))
    assert tuple(id(pt) for pt in by_cm.grid.points) == (id(GP[0]), id(GP[7]))
    assert by_cm.high_kb == (0, 1_000)
    assert by_cm.zram_limit_kb == (0, 1_000)
    assert by_cm.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in by_cm.rows] == [0.0, 4.5]

    # 3) 两轴分组（high × compress_ms_per_mb）、free_floor_kb 降序每组取 1：
    #    (0, 0.0) → R0；(0, 5.12) → R1；(1000, 0.0) → R6；(1000, 5.12) → R7；(1600, 0.0) → R10；(1600, 5.12) → R11
    two = mq.top_grid_by(["group.bg.high_kb", CM_AXIS], "free_floor_kb", 1, maximize=True)
    assert tuple(id(r) for r in two.rows) == tuple(
        id(R[i]) for i in (0, 1, 6, 7, 10, 11)
    )
    assert two.high_kb == (0, 1_000, 1_600)
    assert two.zram_limit_kb == (0, 1_000)
    assert two.compress_ms_per_mb == (0.0, 5.12)
    assert [r.free_floor_kb for r in two.rows] == [2_700, 2_700, 3_350, 3_350, 3_200, 3_200]

    # 4) 按 zram_limit_kb 分组、compress_ms 降序每组取 2：
    #    zram=0 组（行 0,1,4,5,8,9）compress 全 0 → 先 R0 / R1；
    #    zram=1000 组（行 2,3,6,7,10,11）→ R7 (4.5) → R11 (3.0)
    by_zram = mq.top_grid_by(["memcg.zram_limit_kb"], "compress_ms", 2, maximize=True)
    assert tuple(id(r) for r in by_zram.rows) == (id(R[0]), id(R[1]), id(R[7]), id(R[11]))
    assert tuple(id(pt) for pt in by_zram.grid.points) == (
        id(GP[0]),
        id(GP[1]),
        id(GP[7]),
        id(GP[11]),
    )
    assert by_zram.high_kb == (0, 1_000, 1_600)
    assert by_zram.zram_limit_kb == (0, 1_000)
    assert by_zram.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in by_zram.rows] == [0.0, 0.0, 4.5, 3.0]

    # ---- top_grid_multi ----
    # 5) (compress_ms, total_reclaimed_kb) 双降序取 2 → R7 (4.5, 1100) → R11 (3.0, 800)
    multi2 = mq.top_grid_multi(
        ("compress_ms", "total_reclaimed_kb"),
        2,
        maximize=("compress_ms", "total_reclaimed_kb"),
    )
    assert isinstance(multi2, MemcgCostBenefitReport) and multi2 is not mq
    assert tuple(id(r) for r in multi2.rows) == (id(R[7]), id(R[11]))
    assert tuple(id(pt) for pt in multi2.grid.points) == (id(GP[7]), id(GP[11]))
    assert multi2.high_kb == (1_000, 1_600)
    assert multi2.zram_limit_kb == (1_000,)
    assert multi2.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in multi2.rows] == [4.5, 3.0]
    assert [r.total_reclaimed_kb for r in multi2.rows] == [1_100, 800]

    # 6) 同上取 3：第 3 名是 compress_ms=0.0 并列里 total_reclaimed 最大的 R6 (1100)
    multi3 = mq.top_grid_multi(
        ("compress_ms", "total_reclaimed_kb"),
        3,
        maximize=("compress_ms", "total_reclaimed_kb"),
    )
    assert tuple(id(r) for r in multi3.rows) == (id(R[7]), id(R[11]), id(R[6]))
    assert tuple(id(pt) for pt in multi3.grid.points) == (id(GP[7]), id(GP[11]), id(GP[6]))
    assert multi3.high_kb == (1_000, 1_600)
    assert multi3.zram_limit_kb == (1_000,)
    assert multi3.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in multi3.rows] == [4.5, 3.0, 0.0]
    assert [r.total_reclaimed_kb for r in multi3.rows] == [1_100, 800, 1_100]

    # 7) (total_reclaimed_kb, compress_ms) 升序取 2：reclaimed=0 组（R0 / R1，compress 都 0.0 并列保原序）
    multi_asc = mq.top_grid_multi(("total_reclaimed_kb", "compress_ms"), 2)
    assert tuple(id(r) for r in multi_asc.rows) == (id(R[0]), id(R[1]))
    assert multi_asc.high_kb == (0,)
    assert multi_asc.zram_limit_kb == (0,)
    assert multi_asc.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in multi_asc.rows] == [0, 0]

    # 8) 单指标与 top_grid 同序：compress_ms 降序取 3 与 top_grid 一致
    assert tuple(
        id(r)
        for r in mq.top_grid_multi(("compress_ms",), 3, maximize=("compress_ms",)).rows
    ) == tuple(id(r) for r in mq.top_grid("compress_ms", 3, maximize=True).rows)
    assert tuple(
        id(r) for r in mq.top_grid_multi(("compress_ms",), 3, maximize=("compress_ms",)).rows
    ) == (id(R[7]), id(R[11]), id(R[0]))

    # 9) 报错：未知指标（含网格规范轴名）/ metrics 入参 / maximize / group_by / 轴错
    assert (
        _val_err(lambda: mq.top_grid_multi(("bogus",), 1))
        == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: mq.top_grid_multi(("group.bg.high_kb",), 1))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert (
        _val_err(lambda: mq.top_grid_multi("compress_ms", 1))
        == "metrics 必须是指标名序列（如 ['compress_ms']），不能只传一个字符串 'compress_ms'"
    )
    assert _val_err(lambda: mq.top_grid_multi((), 1)) == "metrics 不能为空"
    assert (
        _val_err(lambda: mq.top_grid_multi(("compress_ms", "compress_ms"), 1))
        == "metrics 不能有重复指标 'compress_ms'"
    )
    assert (
        _val_err(lambda: mq.top_grid_multi(("compress_ms",), 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert (
        _val_err(lambda: mq.top_grid_multi(("compress_ms",), 1, maximize="bogus"))
        == "maximize 含有不在 metrics 中的指标: 'bogus'"
    )
    axes_txt = ", ".join(mq.grid.axis_names)
    assert (
        _val_err(lambda: mq.top_grid_by("group.bg.high_kb", "compress_ms", 1))
        == "group_by 必须是轴名序列（如 ['group.bg.high_kb']），不能只传一个字符串 'group.bg.high_kb'"
    )
    assert _val_err(lambda: mq.top_grid_by([], "compress_ms", 1)) == "group_by 不能为空"
    assert (
        _val_err(lambda: mq.top_grid_by(["memcg.kill_adj"], "compress_ms", 1))
        == f"未知轴 'memcg.kill_adj'（本网格的轴: {axes_txt}）"
    )
    assert _val_err(lambda: mq.top_grid_by(["bogus"], "compress_ms", 1)).startswith(
        "无法识别的轴名 'bogus'"
    )
    assert (
        _val_err(lambda: mq.top_grid_by([BG_HIGH, "group.bg.high_kb"], "compress_ms", 1))
        == "group_by 需要 2 个不同的轴（'group.bg.high_kb' 重复）"
    )
    assert (
        _val_err(lambda: mq.top_grid_by([BG_HIGH], "bogus", 1))
        == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: mq.top_grid_by([BG_HIGH], "group.bg.high_kb", 1))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert (
        _val_err(lambda: mq.top_grid_by([BG_HIGH], "compress_ms", 1, maximize=0))
        == "maximize 必须是 bool，得到 0"
    )
    assert (
        _val_err(lambda: mq.top_grid_by([BG_HIGH], "compress_ms", 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert _val_err(lambda: mq.top_grid_by([BG_HIGH], "", 1)) == "metric 必须是非空字符串，得到 ''"

    # 10) 原报告不被修改
    assert len(mq) == 12
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    assert tuple(id(r) for r in mq.rows) == tuple(id(R[i]) for i in range(12))
    assert tuple(id(pt) for pt in mq.grid.points) == tuple(id(GP[i]) for i in range(12))


# ---------------------------------------------------------------------------
# GO：整机联动两层（memcg_global_whatif / memcg_global_cost_benefit）
# ---------------------------------------------------------------------------


def test_top_grid_multi_and_by_on_global_whatif_and_report():
    """走查 GO：整机联动 CP 2×2 网格与 DI 3 行报告 —— 多指标 Top-N、分组 Top-N、轴收窄与报错。"""
    # ---- 整机联动 what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert isinstance(res, MemcgGlobalWhatIfResult)
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points
    cp_axes = {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}

    # 1) 按 min_adj 分组、lmkd_kills 升序每组取 1：min_adj=800 组 [g0, g1] 并列 2 取先 g0；min_adj=850 组 g2
    by_adj = res.top_grid_by(["link.lmkd.min_adj"], "lmkd_kills", 1)
    assert isinstance(by_adj, MemcgGlobalWhatIfResult) and by_adj is not res
    assert tuple(id(p) for p in by_adj.points) == (id(pts[0]), id(pts[2]))
    assert by_adj.axis_names == res.axis_names
    assert by_adj.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0,)}
    assert _cp_params(by_adj) == [(800, 0), (850, 0)]
    assert by_adj.values("lmkd_kills") == [2, 1]

    # 2) 按 kill_timeout_ms 分组、lmkd_blocked_steps 降序每组取 1：
    #    timeout=0 组 g0 (0) / g2 (3) → g2；timeout=1000 组 g1 (2) / g3 (3) → g3
    by_to = res.top_grid_by(["link.lmkd.kill_timeout_ms"], "lmkd_blocked_steps", 1, maximize=True)
    assert tuple(id(p) for p in by_to.points) == (id(pts[2]), id(pts[3]))
    assert by_to.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert _cp_params(by_to) == [(850, 0), (850, 1000)]
    assert by_to.values("lmkd_blocked_steps") == [3, 3]

    # 3) 两轴分组 = 每组一个点 → 回到原网格顺序
    two = res.top_grid_by([MIN_ADJ, TIMEOUT], "lmkd_kills", 1)
    assert tuple(id(p) for p in two.points) == (
        id(pts[0]),
        id(pts[1]),
        id(pts[2]),
        id(pts[3]),
    )
    assert two.axis_values == cp_axes
    assert _cp_params(two) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]

    # 4) 多指标 (lmkd_kills, lmkd_blocked_steps) 升序取 3：kills=1 的 g2 / g3 在前（blocked 都 3），
    #    再 kills=2 里 blocked 小的 g0 → [g2, g3, g0]
    multi3 = res.top_grid_multi(("lmkd_kills", "lmkd_blocked_steps"), 3)
    assert isinstance(multi3, MemcgGlobalWhatIfResult) and multi3 is not res
    assert tuple(id(p) for p in multi3.points) == (id(pts[2]), id(pts[3]), id(pts[0]))
    assert multi3.axis_names == res.axis_names
    assert multi3.axis_values == cp_axes
    assert _cp_params(multi3) == [(850, 0), (850, 1000), (800, 0)]
    assert multi3.values("lmkd_kills") == [1, 1, 2]
    assert multi3.values("lmkd_blocked_steps") == [3, 3, 0]

    # 5) 同上取 3 但 maximize 给 lmkd_blocked_steps：kills=2 组内 blocked 大的 g1 (2) 排在 g0 (0) 前 → [g2, g3, g1]
    multi3_max = res.top_grid_multi(
        ("lmkd_kills", "lmkd_blocked_steps"), 3, maximize=("lmkd_blocked_steps",)
    )
    assert tuple(id(p) for p in multi3_max.points) == (id(pts[2]), id(pts[3]), id(pts[1]))
    assert _cp_params(multi3_max) == [(850, 0), (850, 1000), (800, 1000)]
    assert multi3_max.values("lmkd_blocked_steps") == [3, 3, 2]

    # 6) 全量 4：升序 (kills, blocked) → g2 / g3 (1,3) → g0 (2,0) → g1 (2,2)
    full = res.top_grid_multi(("lmkd_kills", "lmkd_blocked_steps"), 99)
    assert tuple(id(p) for p in full.points) == (
        id(pts[2]),
        id(pts[3]),
        id(pts[0]),
        id(pts[1]),
    )
    assert full.axis_values == cp_axes
    assert full.values("lmkd_kills") == [1, 1, 2, 2]
    assert full.values("lmkd_blocked_steps") == [3, 3, 0, 2]

    # 7) 单指标与 top_grid 同序
    assert tuple(id(p) for p in res.top_grid_multi(("lmkd_kills",), 2).points) == tuple(
        id(p) for p in res.top_grid("lmkd_kills", 2).points
    )
    assert tuple(id(p) for p in res.top_grid_multi(("lmkd_kills",), 2).points) == (
        id(pts[2]),
        id(pts[3]),
    )

    # 8) 报错：未知指标 / None 派生指标 / metrics 入参 / maximize / 轴错 / group_by 入参
    assert (
        _val_err(lambda: res.top_grid_multi(("bogus",), 1))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(lambda: res.top_grid_multi(("first_under_min_step",), 1))
        == "指标 'first_under_min_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: res.top_grid_by([MIN_ADJ], "first_under_min_step", 1))
        == "指标 'first_under_min_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(
            lambda: res.top_grid_multi(
                ("lmkd_kills",), 1, maximize=["lmkd_kills", "bogus"]
            )
        )
        == "maximize 含有不在 metrics 中的指标: 'bogus'"
    )
    assert (
        _val_err(
            lambda: res.top_grid_multi(
                ("lmkd_kills", "bogus"), 1, maximize=["bogus"]
            )
        )
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(lambda: res.top_grid_multi(("lmkd_kills", "lmkd_kills"), 1))
        == "metrics 不能有重复指标 'lmkd_kills'"
    )
    assert (
        _val_err(lambda: res.top_grid_by(["link.low_kb"], "lmkd_kills", 1))
        == "未知轴 'link.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）"
    )
    assert _val_err(lambda: res.top_grid_by(["min_adj"], "lmkd_kills", 1)).startswith(
        "无法识别的轴名 'min_adj'"
    )
    assert (
        _val_err(lambda: res.top_grid_by(["link.lmkd.min_adj", MIN_ADJ], "lmkd_kills", 1))
        == "group_by 需要 2 个不同的轴（'link.lmkd.min_adj' 重复）"
    )
    assert (
        _val_err(lambda: res.top_grid_by("link.lmkd.min_adj", "lmkd_kills", 1))
        == "group_by 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 'link.lmkd.min_adj'"
    )
    assert _val_err(lambda: res.top_grid_by([], "lmkd_kills", 1)) == "group_by 不能为空"
    assert (
        _val_err(lambda: res.top_grid_by([MIN_ADJ], "lmkd_kills", 1, maximize=0))
        == "maximize 必须是 bool，得到 0"
    )
    assert (
        _val_err(lambda: res.top_grid_by([MIN_ADJ], "lmkd_kills", 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    # 原网格不被修改
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.axis_values == cp_axes

    # ---- 整机联动代价-收益报告：DI 3 行 ----
    rep = _ct_report()
    assert len(rep) == 3
    assert isinstance(rep, MemcgGlobalCostBenefitReport)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    R = rep.rows
    GP = rep.grid.points

    # 9) 按 low_kb 分组（只有 500 一组）、lmkd_kills 升序取 2：行 2 (1) → 行 0 (2，与行 1 并列取先)
    by_low = rep.top_grid_by(["link.low_kb"], "lmkd_kills", 2)
    assert isinstance(by_low, MemcgGlobalCostBenefitReport) and by_low is not rep
    assert tuple(id(r) for r in by_low.rows) == (id(R[2]), id(R[0]))
    assert tuple(id(pt) for pt in by_low.grid.points) == (id(GP[2]), id(GP[0]))
    assert by_low.lmkd_kill_timeout_ms == (0, 2000)
    assert by_low.low_kb == (500,)
    assert by_low.protect_low == (True,)
    assert by_low.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 2000)}
    assert [r.lmkd_kills for r in by_low.rows] == [1, 2]
    assert [r.lmkd_blocked_steps for r in by_low.rows] == [3, 0]

    # 10) 按 kill_timeout_ms 分组（每组 1 行）、lmkd_blocked_steps 降序每组取 1 → 原顺序 3 行，全部属性不变
    by_to = rep.top_grid_by(["link.lmkd.kill_timeout_ms"], "lmkd_blocked_steps", 1, maximize=True)
    assert tuple(id(r) for r in by_to.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert tuple(id(pt) for pt in by_to.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert by_to.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert by_to.low_kb == (500,)
    assert by_to.protect_low == (True,)
    assert by_to.grid.axis_values == {
        LOW: (500,),
        PROTECT: (True,),
        TIMEOUT: (0, 1000, 2000),
    }
    assert [r.lmkd_blocked_steps for r in by_to.rows] == [0, 2, 3]

    # 11) 同上每组取 2（组内只有 1 行）→ 仍 3 行
    by_to2 = rep.top_grid_by(["link.lmkd.kill_timeout_ms"], "lmkd_blocked_steps", 2, maximize=True)
    assert tuple(id(r) for r in by_to2.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert by_to2.lmkd_kill_timeout_ms == (0, 1000, 2000)

    # 12) 多指标 (lmkd_kills, lmkd_blocked_steps) 升序取 3 → 行 2 (1,3) → 行 0 (2,0) → 行 1 (2,2)
    multi3 = rep.top_grid_multi(("lmkd_kills", "lmkd_blocked_steps"), 3)
    assert isinstance(multi3, MemcgGlobalCostBenefitReport) and multi3 is not rep
    assert tuple(id(r) for r in multi3.rows) == (id(R[2]), id(R[0]), id(R[1]))
    assert tuple(id(pt) for pt in multi3.grid.points) == (id(GP[2]), id(GP[0]), id(GP[1]))
    assert multi3.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert multi3.low_kb == (500,)
    assert multi3.protect_low == (True,)
    assert [r.lmkd_kills for r in multi3.rows] == [1, 2, 2]
    assert [r.lmkd_blocked_steps for r in multi3.rows] == [3, 0, 2]
    # 与单指标 top_grid 全排序同序
    assert tuple(
        id(r) for r in multi3.rows
    ) == tuple(id(r) for r in rep.top_grid("lmkd_kills", 99).rows)

    # 13) (lmkd_blocked_steps, lmkd_kills) 取 2、maximize 只给 blocked_steps：blocked 降序 → 行 2 (3) → 行 1 (2)
    multi2 = rep.top_grid_multi(
        ("lmkd_blocked_steps", "lmkd_kills"), 2, maximize=("lmkd_blocked_steps",)
    )
    assert tuple(id(r) for r in multi2.rows) == (id(R[2]), id(R[1]))
    assert tuple(id(pt) for pt in multi2.grid.points) == (id(GP[2]), id(GP[1]))
    assert multi2.lmkd_kill_timeout_ms == (1000, 2000)
    assert multi2.low_kb == (500,)
    assert multi2.protect_low == (True,)
    assert multi2.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1000, 2000)}
    assert [r.lmkd_blocked_steps for r in multi2.rows] == [3, 2]
    assert [r.lmkd_kills for r in multi2.rows] == [1, 2]

    # 14) 单指标与 top_grid 同序；子报告上的既有视图照常可用
    assert tuple(id(r) for r in rep.top_grid_multi(("lmkd_kills",), 2).rows) == tuple(
        id(r) for r in rep.top_grid("lmkd_kills", 2).rows
    )
    single = rep.top_grid_multi(("lmkd_kills",), 1)
    assert tuple(id(r) for r in single.rows) == (id(R[2]),)
    assert single.lmkd_kill_timeout_ms == (2000,)
    assert single.low_kb == (500,) and single.protect_low == (True,)
    assert single.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2000,)}
    pids = single.kills_by_pid()
    assert list(pids.keys()) == [101]
    assert pids[101]["kills"] == 1 and pids[101]["ts_ms"] == (0,)

    # 15) 报错：未知指标（含派生指标 first_under_min_step）/ metrics 入参 / maximize / 轴错 / group_by 入参
    assert (
        _val_err(lambda: rep.top_grid_multi(("bogus",), 1))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.top_grid_multi(("first_under_min_step",), 1))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(lambda: rep.top_grid_multi("lmkd_kills", 1))
        == "metrics 必须是指标名序列（如 ['lmkd_kills']），不能只传一个字符串 'lmkd_kills'"
    )
    assert _val_err(lambda: rep.top_grid_multi((), 1)) == "metrics 不能为空"
    assert (
        _val_err(lambda: rep.top_grid_multi(("lmkd_kills", "lmkd_kills"), 1))
        == "metrics 不能有重复指标 'lmkd_kills'"
    )
    assert (
        _val_err(lambda: rep.top_grid_multi(("lmkd_kills",), 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert (
        _val_err(lambda: rep.top_grid_multi(("lmkd_kills",), 1, maximize="bogus"))
        == "maximize 含有不在 metrics 中的指标: 'bogus'"
    )
    assert (
        _val_err(lambda: rep.top_grid_multi(("lmkd_kills",), 1, maximize=True))
        == "maximize 必须是指标名序列或单个指标名，得到 True"
    )
    axes_txt = ", ".join(rep.grid.axis_names)
    assert (
        _val_err(lambda: rep.top_grid_by(["link.min_kb"], "lmkd_kills", 1))
        == f"未知轴 'link.min_kb'（本网格的轴: {axes_txt}）"
    )
    assert _val_err(lambda: rep.top_grid_by(["bogus"], "lmkd_kills", 1)).startswith(
        "无法识别的轴名 'bogus'"
    )
    assert (
        _val_err(lambda: rep.top_grid_by("link.low_kb", "lmkd_kills", 1))
        == "group_by 必须是轴名序列（如 ['link.low_kb']），不能只传一个字符串 'link.low_kb'"
    )
    assert _val_err(lambda: rep.top_grid_by([], "lmkd_kills", 1)) == "group_by 不能为空"
    assert (
        _val_err(lambda: rep.top_grid_by([LOW, "link.low_kb"], "lmkd_kills", 1))
        == "group_by 需要 2 个不同的轴（'link.low_kb' 重复）"
    )
    assert (
        _val_err(lambda: rep.top_grid_by([LOW], "bogus", 1))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.top_grid_by([LOW], "first_under_min_step", 1))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(lambda: rep.top_grid_by([LOW], "lmkd_kills", 1, maximize="yes"))
        == "maximize 必须是 bool，得到 'yes'"
    )
    assert (
        _val_err(lambda: rep.top_grid_by([LOW], "lmkd_kills", 0))
        == "n 必须是 >= 1 的整数，得到 0"
    )

    # 16) 原报告不被修改
    assert len(rep) == 3
    assert [r.lmkd_kills for r in rep.rows] == [2, 2, 1]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1000, 2000)}
    assert tuple(id(r) for r in rep.rows) == (id(R[0]), id(R[1]), id(R[2]))
