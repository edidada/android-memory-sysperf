"""what-if 网格 / 代价-收益报告的派生指标过滤 `filter_grid` 推广自测（7.42；knowledge/04 第 4.27 节）。

7.41 的 `filter_grid` 只挂在整机联动两层（`MemcgGlobalWhatIfResult` / `MemcgGlobalCostBenefitReport`）。
7.42 把同一套只读过滤层推广到其余四个 what-if / 代价-收益结果类（它们没有 `subset` / `slice_grid`，只按指标过滤）：
`memcg_whatif.MemcgWhatIfResult`、`lmkd_whatif.WhatIfResult`、`cost_benefit.CostBenefitReport`、
`memcg_cost_benefit.MemcgCostBenefitReport`。

走查 FK ~ FQ：
- FK `lmkd_whatif.WhatIfResult.filter_grid`：走查 D 2×2 真实网格（`backpressure.some_threshold ∈ {40.0, 6.0}` ×
  `ro.lmk.thrashing_limit ∈ {50.0, 300.0}`：`kills [1, 0, 0, 0]`、`lmkd_kills [1, 0, 0, 0]`、`reclaimed_file_kb
  [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`）；
- FL `memcg_whatif.MemcgWhatIfResult.filter_grid`：走查 O 6 点（`group.bg.high_kb [0, 1 000, 1 600]` ×
  `memcg.zram_limit_kb [0, 1 000]`：`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb
  [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`group.app.max_kb
  [0, 1 300, 1 600]` × `memcg.compress_ratio [2.0, 4.0]`：`oom_kills_total [0, 0, 1, 1, 0, 0]`、
  `first_oom_kill_step [None, None, 3, 3, None, None]`）；
- FM `CostBenefitReport.filter_grid`：走查 G 4 行（`some_threshold [6.0, 20.0]` × `swap_cost_some_per_mb
  [0.0, 2.56]`：`peak_some [23.0, 26.0, 30.0, 33.0]`、`backpressure_steps [2, 2, 1, 1]`、
  `backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`）；
- FN `MemcgCostBenefitReport.filter_grid`：走查 Q 12 行（`group.bg.high_kb [0, 1 000, 1 600]` ×
  `memcg.zram_limit_kb [0, 1 000]` × `memcg.compress_ms_per_mb [0.0, 5.12]`：`compress_ms [0, 0, 0, 0, 0, 0, 0, 4.5,
  0, 0, 0, 3.0]`、`free_floor_kb [2 700, 2 700, 2 700, 2 700, 2 900, 2 900, 3 350, 3 350, 2 900, 2 900, 3 200, 3 200]`）；
- FO 假点语义：6 运算符与 `None` / `bool` / `NaN` / 字符串 / 列表 / 不可比较阈值、短路、链式；
- FP 合成 `CostBenefitReport`：4 轴（`some_thresholds × swap_cost_some_per_mb × zram_limit_kb × compress_ratio`）
  收窄、未扫轴保持 `()`、`REPORT_FIELD_AXES` 覆盖全部 17 个轴元组字段；
- FQ 合成 `MemcgCostBenefitReport`（high / zram / 压缩比 3 轴）+ `check_filter_where` 直接校验 + 四个模块导出同一 `MetricWhere`。
"""
import itertools
from dataclasses import fields

import pytest

import sysperf.cost_benefit as cost_benefit_mod
import sysperf.lmkd_whatif as lmkd_whatif_mod
import sysperf.memcg_cost_benefit as memcg_cost_benefit_mod
import sysperf.memcg_whatif as memcg_whatif_mod
from sysperf.cost_benefit import (
    COMPRESS_RATIO_AXIS as CB_COMPRESS_RATIO_AXIS,
    SOME_THRESHOLD_AXIS as CB_SOME_THRESHOLD_AXIS,
    SWAP_COST_AXIS as CB_SWAP_COST_AXIS,
    ZRAM_LIMIT_AXIS as CB_ZRAM_LIMIT_AXIS,
    REPORT_FIELD_AXES as CB_REPORT_FIELD_AXES,
    CostBenefitReport,
    CostBenefitRow,
    run_cost_benefit_scan,
)
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfPoint, WhatIfResult, run_grid
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_cost_benefit import (
    REPORT_FIELD_AXES as MEMCG_CB_REPORT_FIELD_AXES,
    MemcgCostBenefitReport,
    MemcgCostBenefitRow,
    run_memcg_cost_benefit_scan,
)
from sysperf.memcg_global_filter import (
    FILTER_GRID_NO_CONDITIONS,
    MetricWhere,
    check_filter_where,
)
from sysperf.memcg_whatif import MemcgWhatIfPoint, MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_lmkd_whatif / test_memcg_whatif / test_cost_benefit /
# test_memcg_cost_benefit 同口径，走查 D / O / P / G / Q）
# ---------------------------------------------------------------------------


def _lmkd_base_config() -> SimConfig:
    """走查 D 底配置（knowledge/12 7.8 节）。"""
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
    """走查 G 底配置：走查 E/F 场景 + swap_cost(scope=all, compress_ms_per_mb=5.12)。"""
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
# FK：lmkd_whatif.WhatIfResult.filter_grid（走查 D 2×2）
# ---------------------------------------------------------------------------


def test_filter_grid_lmkd_whatif_walkthrough_d():
    result = _walk_d_grid()
    assert len(result) == 4
    # 网格顺序与走查 D 一致：(40, 50) 杀 / (40, 300) 不杀 / (6, 50) 与 (6, 300) 反压不杀
    assert result.values("kills") == [1, 0, 0, 0]
    assert result.values("first_kill_step") == [2, None, None, None]
    assert result.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert result.values("backpressure_steps") == [0, 0, 2, 2]

    # 1) 单条件 kills >= 1 → 只留第 1 个点 (40.0, 50.0)，两条轴都收窄到单值
    sub = result.filter_grid(("kills", ">=", 1))
    assert isinstance(sub, WhatIfResult) and sub is not result
    assert len(sub) == 1
    assert sub.axis_names == result.axis_names
    assert sub.axis_values == {
        "backpressure.some_threshold": (40.0,),
        "lmkd.thrashing_limit": (50.0,),
    }
    assert sub.points[0] is result.points[0]
    assert sub.values("kills") == [1]
    assert sub.values("first_kill_step") == [2]
    # 四种写法（MetricWhere / 映射 / list 三元组 / 单元素 list）与新对象逐点一致
    for variant in (
        MetricWhere("kills", ">=", 1),
        {"metric": "kills", "op": ">=", "value": 1},
        ["kills", ">=", 1],
        [("kills", ">=", 1)],
    ):
        other = result.filter_grid(variant)
        assert other is not sub
        assert tuple(id(p) for p in other.points) == (id(result.points[0]),)
        assert other.axis_values == sub.axis_values
    # 子网格查询照常：单格 pivot / find 唯一值
    assert sub.pivot("backpressure.some_threshold", "lmkd.thrashing_limit", "kills") == {
        (40.0, 50.0): 1.0
    }
    assert sub.find({"backpressure.some_threshold": 40.0}) is result.points[0]
    # 原结果不被修改
    assert len(result) == 4
    assert result.axis_values == {
        "backpressure.some_threshold": (40.0, 6.0),
        "lmkd.thrashing_limit": (50.0, 300.0),
    }

    # 2) reclaimed_file_kb >= 800 → 走查 D 的 (6.0, 50.0) / (6.0, 300.0) 两点
    sub2 = result.filter_grid(("reclaimed_file_kb", ">=", 800))
    assert [p.params for p in sub2.points] == [
        {"backpressure.some_threshold": 6.0, "lmkd.thrashing_limit": 50.0},
        {"backpressure.some_threshold": 6.0, "lmkd.thrashing_limit": 300.0},
    ]
    assert sub2.axis_values == {
        "backpressure.some_threshold": (6.0,),
        "lmkd.thrashing_limit": (50.0, 300.0),
    }
    assert sub2.points[0] is result.points[2] and sub2.points[1] is result.points[3]
    assert sub2.values("backpressure_steps") == [2, 2]
    assert sub2.values("backpressure_file_kb") == [400, 400]

    # 3) 多条条件 AND：只有 (40.0, 50.0) 同时满足 kills >= 1 且 backpressure_steps == 0
    sub3 = result.filter_grid([("kills", ">=", 1), ("backpressure_steps", "==", 0)])
    assert tuple(id(p) for p in sub3.points) == (id(result.points[0]),)
    # 三条条件（三元组序列）同样按 AND
    sub4 = result.filter_grid(
        (("kills", ">=", 1), ("backpressure_steps", "==", 0), ("reclaimed_file_kb", "==", 600))
    )
    assert tuple(id(p) for p in sub4.points) == (id(result.points[0]),)

    # 4) first_kill_step（None / 非 None）：== None → 3 个没杀的点；== 2 / != None → 只留第 1 个点
    unscathed = result.filter_grid(("first_kill_step", "==", None))
    assert tuple(id(p) for p in unscathed.points) == (
        id(result.points[1]),
        id(result.points[2]),
        id(result.points[3]),
    )
    # 第 2 个点 (40.0, 300.0) 在 some_threshold 轴上是 40.0、在 thrashing_limit 轴上是 300.0，其余两值是 6.0 / 50.0
    assert unscathed.axis_values == {
        "backpressure.some_threshold": (40.0, 6.0),
        "lmkd.thrashing_limit": (50.0, 300.0),
    }
    assert tuple(id(p) for p in result.filter_grid(("first_kill_step", "==", 2)).points) == (
        id(result.points[0]),
    )
    assert tuple(id(p) for p in result.filter_grid(("first_kill_step", "!=", None)).points) == (
        id(result.points[0]),
    )
    assert tuple(id(p) for p in result.filter_grid(MetricWhere("kills", ">=", 1)).points) == (
        id(result.points[0]),
    )

    # 5) 链式：kills == 0（3 点）→ reclaimed_file_kb >= 800（2 点）→ backpressure_steps <= 1（空）
    sub5 = result.filter_grid(("kills", "==", 0))
    assert tuple(id(p) for p in sub5.points) == (
        id(result.points[1]),
        id(result.points[2]),
        id(result.points[3]),
    )
    sub6 = sub5.filter_grid(("reclaimed_file_kb", ">=", 800))
    assert tuple(id(p) for p in sub6.points) == (id(result.points[2]), id(result.points[3]))
    assert sub6.axis_values == {
        "backpressure.some_threshold": (6.0,),
        "lmkd.thrashing_limit": (50.0, 300.0),
    }
    with pytest.raises(ValueError) as exc_info:
        sub6.filter_grid(("backpressure_steps", "<=", 1))
    assert str(exc_info.value) == (
        "按指标条件 backpressure_steps <= 1 过滤后没有任何点（当前网格共 2 个点）"
    )

    # 6) 空结果 / 未知指标 / 空条件 / bool 与不可比较阈值
    with pytest.raises(ValueError) as exc_info:
        result.filter_grid([("kills", ">=", 1), ("backpressure_steps", ">=", 1)])
    assert str(exc_info.value) == (
        "按指标条件 kills >= 1 且 backpressure_steps >= 1 过滤后没有任何点（当前网格共 4 个点）"
    )
    with pytest.raises(ValueError) as exc_info:
        result.filter_grid(("nope", "==", 1))
    assert str(exc_info.value) == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    for empty in (None, [], (), set(), iter(())):
        with pytest.raises(ValueError) as exc_info:
            result.filter_grid(empty)
        assert str(exc_info.value) == FILTER_GRID_NO_CONDITIONS
    with pytest.raises(ValueError) as exc_info:
        result.filter_grid(("kills", "==", True))
    assert str(exc_info.value) == "指标 'kills' 的阈值 True 是 bool，但取值 1 不是 bool"
    with pytest.raises(ValueError) as exc_info:
        result.filter_grid(("kills", ">=", "a"))
    assert str(exc_info.value) == "指标 'kills' 的取值 1 与阈值 'a' 无法比较（>=）"
    # 连续报错后原网格仍是 4 点且坐标未变
    assert len(result) == 4
    assert [p.params for p in result.points] == [
        {"backpressure.some_threshold": 40.0, "lmkd.thrashing_limit": 50.0},
        {"backpressure.some_threshold": 40.0, "lmkd.thrashing_limit": 300.0},
        {"backpressure.some_threshold": 6.0, "lmkd.thrashing_limit": 50.0},
        {"backpressure.some_threshold": 6.0, "lmkd.thrashing_limit": 300.0},
    ]


# ---------------------------------------------------------------------------
# FL：memcg_whatif.MemcgWhatIfResult.filter_grid（走查 O / P）
# ---------------------------------------------------------------------------


def test_filter_grid_memcg_whatif_walkthrough_o_and_p():
    o = _walk_o_grid()
    assert len(o) == 6
    assert o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert o.values("first_oom_kill_step") == [None] * 6
    assert o.values("oom_kill_steps") == [0] * 6

    # 1) throttled_steps == 0 → 点 0 (0, 0) / 点 1 (0, 1 000) / 点 5 (1 600, 1 000)
    sub = o.filter_grid(("group.bg.throttled_steps", "==", 0))
    assert isinstance(sub, MemcgWhatIfResult) and sub is not o
    assert tuple(id(p) for p in sub.points) == (
        id(o.points[0]),
        id(o.points[1]),
        id(o.points[5]),
    )
    assert sub.axis_names == ("group.bg.high_kb", "memcg.zram_limit_kb")
    assert sub.axis_values == {
        "group.bg.high_kb": (0, 1_600),
        "memcg.zram_limit_kb": (0, 1_000),
    }
    assert sub.values("group.bg.throttled_steps") == [0, 0, 0]
    assert sub.values("free_kb") == [2_700, 2_700, 3_200]
    assert sub.marginal("memcg.zram_limit_kb", "free_kb") == {
        0: 2_700.0,
        1_000: (2_700 + 3_200) / 2,
    }

    # 2) throttled_steps >= 1 → 点 2 (1 000, 0) / 点 3 (1 000, 1 000) / 点 4 (1 600, 0)
    sub2 = o.filter_grid(("group.bg.throttled_steps", ">=", 1))
    assert tuple(id(p) for p in sub2.points) == (
        id(o.points[2]),
        id(o.points[3]),
        id(o.points[4]),
    )
    assert sub2.axis_values == {
        "group.bg.high_kb": (1_000, 1_600),
        "memcg.zram_limit_kb": (0, 1_000),
    }

    # 3) 多条 AND：throttled_steps >= 1 且 swapped_kb >= 1 → 只留点 3 (1 000, 1 000)
    sub3 = o.filter_grid(
        [("group.bg.throttled_steps", ">=", 1), ("group.bg.swapped_kb", ">=", 1)]
    )
    assert tuple(id(p) for p in sub3.points) == (id(o.points[3]),)
    assert sub3.axis_values == {
        "group.bg.high_kb": (1_000,),
        "memcg.zram_limit_kb": (1_000,),
    }
    assert sub3.values("free_kb") == [3_350]
    assert sub3.values("group.bg.peak_usage_kb") == [1_500]
    assert sub3.values("group.bg.oom_kills") == [0]

    # 4) 派生指标 first_oom_kill_step == None → 走查 O 全部 6 点没 kill（收窄后轴值与原网格相同）
    all6 = o.filter_grid(("first_oom_kill_step", "==", None))
    assert len(all6) == 6
    assert all6 is not o
    assert all6.axis_values == o.axis_values
    assert tuple(id(p) for p in all6.points) == tuple(id(p) for p in o.points)

    # 5) 空结果 / 未知指标
    with pytest.raises(ValueError) as exc_info:
        o.filter_grid(("oom_kills_total", ">=", 1))
    assert str(exc_info.value) == (
        "按指标条件 oom_kills_total >= 1 过滤后没有任何点（当前网格共 6 个点）"
    )
    with pytest.raises(ValueError) as exc_info:
        o.filter_grid(("no_such", "==", 1))
    assert str(exc_info.value) == (
        "未知指标 'no_such'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )

    # 6) 走查 P：oom_kills_total >= 1 → 点 2 (1 300, 2.0) / 点 3 (1 300, 4.0)，kill 在第 3 步
    p = _walk_p_grid()
    assert len(p) == 6
    assert p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert p.values("oom_kill_steps") == [0, 0, 1, 1, 0, 0]
    killed = p.filter_grid(("oom_kills_total", ">=", 1))
    assert tuple(id(pt) for pt in killed.points) == (id(p.points[2]), id(p.points[3]))
    assert killed.axis_values == {
        "group.app.max_kb": (1_300,),
        "memcg.compress_ratio": (2.0, 4.0),
    }
    assert killed.values("first_oom_kill_step") == [3, 3]
    assert killed.values("group.app.killed_pids") == [[302], [302]]

    no_kill = p.filter_grid(("oom_kill_steps", "==", 0))
    assert tuple(id(pt) for pt in no_kill.points) == (
        id(p.points[0]),
        id(p.points[1]),
        id(p.points[4]),
        id(p.points[5]),
    )
    assert no_kill.axis_values == {
        "group.app.max_kb": (0, 1_600),
        "memcg.compress_ratio": (2.0, 4.0),
    }
    assert no_kill.values("oom_kills_total") == [0, 0, 0, 0]

    # 派生指标 first_oom_kill_step == 3 / 非数值列表相等 / 多条 AND
    assert tuple(id(pt) for pt in p.filter_grid(("first_oom_kill_step", "==", 3)).points) == (
        id(p.points[2]),
        id(p.points[3]),
    )
    assert tuple(id(pt) for pt in p.filter_grid(("group.app.killed_pids", "==", [302])).points) == (
        id(p.points[2]),
        id(p.points[3]),
    )
    sub_p = p.filter_grid([("oom_kills_total", ">=", 1), ("free_kb", ">=", 3_475)])
    assert tuple(id(pt) for pt in sub_p.points) == (id(p.points[3]),)
    assert sub_p.axis_values == {
        "group.app.max_kb": (1_300,),
        "memcg.compress_ratio": (4.0,),
    }
    # None 点上的大小比较报错（第 1 个点没有 kill → first_oom_kill_step 为 None）
    with pytest.raises(ValueError) as exc_info:
        p.filter_grid(("first_oom_kill_step", ">=", 1))
    assert str(exc_info.value) == (
        "指标 'first_oom_kill_step' 在该点为 None，只支持 == / !=，不能用 '>='"
    )
    with pytest.raises(ValueError) as exc_info:
        p.filter_grid(())
    assert str(exc_info.value) == FILTER_GRID_NO_CONDITIONS
    # 原网格不变
    assert len(o) == 6 and len(p) == 6
    assert o.axis_values["group.bg.high_kb"] == (0, 1_000, 1_600)
    assert p.axis_values["group.app.max_kb"] == (0, 1_300, 1_600)


# ---------------------------------------------------------------------------
# FM：cost_benefit.CostBenefitReport.filter_grid（走查 G 4 行）
# ---------------------------------------------------------------------------


def test_filter_grid_cost_benefit_report_walkthrough_g():
    report = _walk_g_report()
    assert len(report) == 4
    assert [r.peak_some for r in report.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in report.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in report.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.kills for r in report.rows] == [0, 0, 0, 0]

    # 1) peak_some <= 26.0 → A (6.0, 0.0) / B (6.0, 2.56)
    sub = report.filter_grid(("peak_some", "<=", 26.0))
    assert isinstance(sub, CostBenefitReport) and sub is not report
    assert len(sub) == 2
    assert tuple(id(r) for r in sub.rows) == (id(report.rows[0]), id(report.rows[1]))
    assert tuple(id(p) for p in sub.grid.points) == (
        id(report.grid.points[0]),
        id(report.grid.points[1]),
    )
    assert sub.some_thresholds == (6.0,)
    assert sub.swap_cost_some_per_mb == (0.0, 2.56)
    assert sub.grid.axis_names == report.grid.axis_names
    assert sub.grid.axis_values == {
        "backpressure.some_threshold": (6.0,),
        "swap_cost.swap_cost_some_per_mb": (0.0, 2.56),
    }
    # 未扫描的 15 个可选轴仍为空元组
    assert sub.target_margin_kb == ()
    assert sub.zram_limit_kb == ()
    assert sub.compress_ratio == ()
    assert sub.swap_in_page_kb == ()
    assert sub.swap_in_heat_decay == ()
    assert sub.zram_compress_order == ()
    assert sub.zram_compress_some_per_compress_ms == ()
    # 子报告查询：find / pareto / rows_by_threshold 都只在保留行里找
    assert sub.find(6.0, 2.56) is report.rows[1]
    assert sub.find(6.0, 0.0) is report.rows[0]
    with pytest.raises(KeyError):
        sub.find(20.0, 0.0)
    assert [r.swap_cost_some_per_mb for r in sub.pareto()] == [0.0]
    assert sub.rows_by_threshold(6.0) == [report.rows[0], report.rows[1]]
    with pytest.raises(KeyError):
        sub.rows_by_threshold(20.0)
    # 原报告不变
    assert len(report) == 4
    assert report.some_thresholds == (6.0, 20.0)
    assert report.grid.axis_values["backpressure.some_threshold"] == (6.0, 20.0)

    # 2) 多条 AND：backpressure_steps == 1 且 peak_some >= 30.0 → C (20.0, 0.0) / D (20.0, 2.56)
    sub2 = report.filter_grid([("backpressure_steps", "==", 1), ("peak_some", ">=", 30.0)])
    assert tuple(id(r) for r in sub2.rows) == (id(report.rows[2]), id(report.rows[3]))
    assert sub2.some_thresholds == (20.0,)
    assert sub2.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in sub2.rows] == [30.0, 33.0]
    assert [r.peak_some for r in sub2.pareto()] == [30.0]
    assert sub2.rows_by_threshold(20.0) == [report.rows[2], report.rows[3]]

    # 3) backpressure_compress_ms >= 4.0 → A / B；再链式 swap_cost_some_per_mb >= 1.0 → 只剩 B
    sub3 = report.filter_grid(("backpressure_compress_ms", ">=", 4.0))
    assert tuple(id(r) for r in sub3.rows) == (id(report.rows[0]), id(report.rows[1]))
    assert sub3.some_thresholds == (6.0,)
    sub4 = sub3.filter_grid(("swap_cost_some_per_mb", ">=", 1.0))
    assert tuple(id(r) for r in sub4.rows) == (id(report.rows[1]),)
    assert sub4.some_thresholds == (6.0,)
    assert sub4.swap_cost_some_per_mb == (2.56,)
    assert sub4.grid.axis_values == {
        "backpressure.some_threshold": (6.0,),
        "swap_cost.swap_cost_some_per_mb": (2.56,),
    }

    # 4) 行字段 some_threshold（单数，轴快照）与 total_reclaimed_kb（属性）同样可作指标
    high = report.filter_grid(("some_threshold", "==", 20.0))
    assert tuple(id(r) for r in high.rows) == (id(report.rows[2]), id(report.rows[3]))
    assert high.some_thresholds == (20.0,)
    assert high.swap_cost_some_per_mb == (0.0, 2.56)
    everything = report.filter_grid(("total_reclaimed_kb", ">=", 1_400))
    assert len(everything) == 4
    assert everything.grid.axis_values == report.grid.axis_values
    assert everything.some_thresholds == (6.0, 20.0)

    # 5) 空结果 / 未知指标 / 非数值字段 / 规范轴名不能当指标名 / 空条件
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("kills", ">=", 1))
    assert str(exc_info.value) == "按指标条件 kills >= 1 过滤后没有任何行（当前报告共 4 行）"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("nope", "==", 1))
    assert str(exc_info.value) == "未知的 CostBenefitRow 指标 'nope'"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("backpressure.some_threshold", "==", 6.0))
    assert str(exc_info.value) == "未知的 CostBenefitRow 指标 'backpressure.some_threshold'"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("zram_compress_order", "==", "adj"))
    assert str(exc_info.value) == "指标 'zram_compress_order' 不是数值: 'adj'"
    for empty in (None, [], (), iter(())):
        with pytest.raises(ValueError) as exc_info:
            report.filter_grid(empty)
        assert str(exc_info.value) == FILTER_GRID_NO_CONDITIONS
    with pytest.raises(ValueError) as exc_info:
        sub4.filter_grid([])
    assert str(exc_info.value) == FILTER_GRID_NO_CONDITIONS
    # 报错不改原报告 / 已得子报告
    assert len(report) == 4 and len(sub4) == 1


# ---------------------------------------------------------------------------
# FN：memcg_cost_benefit.MemcgCostBenefitReport.filter_grid（走查 Q 12 行）
# ---------------------------------------------------------------------------


def test_filter_grid_memcg_cost_benefit_report_walkthrough_q():
    report = _walk_q_report()
    assert len(report) == 12
    assert [r.compress_ms for r in report.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.free_floor_kb for r in report.rows] == [
        2_700, 2_700, 2_700, 2_700, 2_900, 2_900,
        3_350, 3_350, 2_900, 2_900, 3_200, 3_200,
    ]

    # 1) compress_ms >= 3.0 → 行 7 (1 000, 1 000, 5.12) 与行 11 (1 600, 1 000, 5.12)
    sub = report.filter_grid(("compress_ms", ">=", 3.0))
    assert isinstance(sub, MemcgCostBenefitReport) and sub is not report
    assert len(sub) == 2
    assert sub.group == "bg"
    assert tuple(id(r) for r in sub.rows) == (id(report.rows[7]), id(report.rows[11]))
    assert tuple(id(p) for p in sub.grid.points) == (
        id(report.grid.points[7]),
        id(report.grid.points[11]),
    )
    assert sub.axis_names == (
        "group.bg.high_kb",
        "memcg.zram_limit_kb",
        "memcg.compress_ms_per_mb",
    )
    assert sub.high_kb == (1_000, 1_600)
    assert sub.zram_limit_kb == (1_000,)
    assert sub.compress_ms_per_mb == (5.12,)
    assert sub.compress_ratio == ()
    assert sub.swap_in_kb_per_group_per_step == ()
    assert sub.swap_in_decompress_ms_per_mb == ()
    assert sub.swap_in_cost_some_per_mb == ()
    assert sub.grid.axis_values == {
        "group.bg.high_kb": (1_000, 1_600),
        "memcg.zram_limit_kb": (1_000,),
        "memcg.compress_ms_per_mb": (5.12,),
    }
    # 子报告：find / pareto / score / grid.values 照常
    row7 = sub.find(1_000, 1_000, compress_ms_per_mb=5.12)
    row11 = sub.find(1_600, 1_000, compress_ms_per_mb=5.12)
    assert row7 is report.rows[7] and row7.compress_ms == 4.5
    assert row11 is report.rows[11] and row11.compress_ms == 3.0
    with pytest.raises(KeyError):
        sub.find(1_000, 1_000, compress_ms_per_mb=0.0)
    assert sub.grid.values("group.bg.compress_ms") == [4.5, 3.0]
    # 默认帕累托 (group_peak_usage_kb, throttled_steps, compress_ms)：
    #   行 7 (1 500, 1, 4.5) 与行 11 (2 000, 0, 3.0) 互不支配 → 两行都在前沿
    assert [id(r) for r in sub.pareto()] == [id(report.rows[7]), id(report.rows[11])]
    assert sub.score({"compress_ms": 1.0}) == [
        (report.rows[11], 0.0),
        (report.rows[7], 1.0),
    ]

    # 2) free_floor_kb >= 3 200 → 行 6 / 7 / 10 / 11（high 1 000 / 1 600 × zram 1 000）
    sub2 = report.filter_grid(("free_floor_kb", ">=", 3_200))
    assert tuple(id(r) for r in sub2.rows) == (
        id(report.rows[6]),
        id(report.rows[7]),
        id(report.rows[10]),
        id(report.rows[11]),
    )
    assert sub2.high_kb == (1_000, 1_600)
    assert sub2.zram_limit_kb == (1_000,)
    assert sub2.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in sub2.rows] == [0.0, 4.5, 0.0, 3.0]

    # 3) 子报告上再链式 group_peak_usage_kb <= 1 500 → 行 6 / 7（zram 1 000 时 high 1 000 两行）
    sub3 = sub2.filter_grid(("group_peak_usage_kb", "<=", 1_500))
    assert tuple(id(r) for r in sub3.rows) == (id(report.rows[6]), id(report.rows[7]))
    assert sub3.high_kb == (1_000,)
    assert sub3.zram_limit_kb == (1_000,)
    assert sub3.compress_ms_per_mb == (0.0, 5.12)
    assert [r.group_peak_usage_kb for r in sub3.rows] == [1_500, 1_500]

    # 4) 多条 AND 与等价单条件：total_reclaimed_kb >= 800 选中同样的 4 行
    and_sub = report.filter_grid(
        [("group_peak_usage_kb", "<=", 1_500), ("swapped_kb", ">=", 600)]
    )
    assert tuple(id(r) for r in and_sub.rows) == (id(report.rows[6]), id(report.rows[7]))
    by_total = report.filter_grid(("total_reclaimed_kb", ">=", 800))
    assert tuple(id(r) for r in by_total.rows) == tuple(id(r) for r in sub2.rows)
    assert by_total.high_kb == (1_000, 1_600)
    assert by_total.zram_limit_kb == (1_000,)
    assert by_total.compress_ms_per_mb == (0.0, 5.12)
    # swapped_kb >= 1 → 换出过的 4 行（6 / 7 / 10 / 11）；throttled_steps == 0 → 行 0..3 与 10..11
    assert tuple(id(r) for r in report.filter_grid(("swapped_kb", ">=", 1)).rows) == (
        id(report.rows[6]),
        id(report.rows[7]),
        id(report.rows[10]),
        id(report.rows[11]),
    )
    idle = report.filter_grid(("throttled_steps", "==", 0))
    assert tuple(id(r) for r in idle.rows) == (
        id(report.rows[0]),
        id(report.rows[1]),
        id(report.rows[2]),
        id(report.rows[3]),
        id(report.rows[10]),
        id(report.rows[11]),
    )
    assert idle.high_kb == (0, 1_600)
    assert idle.zram_limit_kb == (0, 1_000)
    assert idle.compress_ms_per_mb == (0.0, 5.12)
    # 轴快照字段 compress_ms_per_mb 直接可作指标
    slow = report.filter_grid(("compress_ms_per_mb", ">=", 5.12))
    assert tuple(id(r) for r in slow.rows) == tuple(id(report.rows[i]) for i in (1, 3, 5, 7, 9, 11))
    assert slow.high_kb == (0, 1_000, 1_600)
    assert slow.compress_ms_per_mb == (5.12,)

    # 5) 空结果 / 未知指标 / 空条件
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("oom_kills", ">=", 1))
    assert str(exc_info.value) == "按指标条件 oom_kills >= 1 过滤后没有任何行（当前报告共 12 行）"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("first_oom_kill_step", "==", None))
    assert str(exc_info.value) == "未知的 MemcgCostBenefitRow 指标 'first_oom_kill_step'"
    for empty in (None, (), set()):
        with pytest.raises(ValueError) as exc_info:
            report.filter_grid(empty)
        assert str(exc_info.value) == FILTER_GRID_NO_CONDITIONS
    with pytest.raises(ValueError) as exc_info:
        sub3.filter_grid(("oom_kills", ">=", 1))
    assert str(exc_info.value) == "按指标条件 oom_kills >= 1 过滤后没有任何行（当前报告共 2 行）"
    # 原报告不变
    assert len(report) == 12
    assert report.high_kb == (0, 1_000, 1_600)
    assert report.compress_ms_per_mb == (0.0, 5.12)


# ---------------------------------------------------------------------------
# FO：假点语义（6 运算符 / None / bool / NaN / 字符串 / 列表 / 短路 / 链式）
# ---------------------------------------------------------------------------


def _synthetic_whatif() -> WhatIfResult:
    axis = "lmkd.lowmem_min_oom_score"
    points = (
        WhatIfPoint(
            params={axis: 0},
            summary={"kills": 0, "flag": True, "ratio": 0.5, "score_tag": "a"},
            kill_steps=(),
        ),
        WhatIfPoint(
            params={axis: 100},
            summary={"kills": 1, "flag": False, "ratio": float("nan"), "score_tag": "b"},
            kill_steps=(2,),
        ),
        WhatIfPoint(
            params={axis: 200},
            summary={"kills": 2, "flag": None, "ratio": 1.5, "score_tag": "c"},
            kill_steps=(2, 3),
        ),
    )
    return WhatIfResult(
        axis_names=(axis,), axis_values={axis: (0, 100, 200)}, points=points
    )


def test_filter_grid_predicate_semantics_on_synthetic_points():
    grid = _synthetic_whatif()
    assert grid.values("kills") == [0, 1, 2]
    assert grid.values("first_kill_step") == [None, 2, 2]
    assert grid.values("kill_steps") == [0, 1, 2]

    # 6 个运算符：kills == 0 / != 0 / < 1 / <= 1 / > 1 / >= 2
    assert tuple(id(p) for p in grid.filter_grid(("kills", "==", 0)).points) == (
        id(grid.points[0]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("kills", "!=", 0)).points) == (
        id(grid.points[1]),
        id(grid.points[2]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("kills", "<", 1)).points) == (
        id(grid.points[0]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("kills", "<=", 1)).points) == (
        id(grid.points[0]),
        id(grid.points[1]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("kills", ">", 1)).points) == (
        id(grid.points[2]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("kills", ">=", 2)).points) == (
        id(grid.points[2]),
    )
    two = grid.filter_grid(("kills", ">=", 1))
    assert two.axis_values == {"lmkd.lowmem_min_oom_score": (100, 200)}
    assert tuple(id(p) for p in two.points) == (id(grid.points[1]), id(grid.points[2]))

    # 字符串相等（== / 不受数值限制）；无匹配 → 空结果报错
    assert tuple(id(p) for p in grid.filter_grid(("score_tag", "==", "a")).points) == (
        id(grid.points[0]),
    )
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid(("score_tag", "==", "z"))
    assert str(exc_info.value) == "按指标条件 score_tag == 'z' 过滤后没有任何点（当前网格共 3 个点）"

    # NaN 取值按 Python 语义：== / 大小比较全 False，!= 为 True
    assert tuple(id(p) for p in grid.filter_grid(("ratio", ">=", 1.0)).points) == (
        id(grid.points[2]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("ratio", "<", 1.0)).points) == (
        id(grid.points[0]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("ratio", "!=", 1.5)).points) == (
        id(grid.points[0]),
        id(grid.points[1]),
    )
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid(("ratio", "==", 0.0))
    assert str(exc_info.value) == "按指标条件 ratio == 0.0 过滤后没有任何点（当前网格共 3 个点）"

    # bool 与 None：只认 == / !=
    assert tuple(id(p) for p in grid.filter_grid(("flag", "==", True)).points) == (
        id(grid.points[0]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("flag", "!=", True)).points) == (
        id(grid.points[1]),
        id(grid.points[2]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("flag", "==", None)).points) == (
        id(grid.points[2]),
    )
    assert tuple(id(p) for p in grid.filter_grid(("first_kill_step", "==", None)).points) == (
        id(grid.points[0]),
    )
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid(("flag", ">", True))
    assert str(exc_info.value) == "bool 阈值 True 只支持 == / !=（指标 'flag' 用了 '>'）"
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid(("kills", "==", True))
    assert str(exc_info.value) == "指标 'kills' 的阈值 True 是 bool，但取值 0 不是 bool"
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid(("flag", "==", 1))
    assert str(exc_info.value) == "指标 'flag' 的取值 True 是 bool，不能与 1 比较"
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid(("ratio", "==", float("nan")))
    assert str(exc_info.value) == "指标条件 'ratio' 的阈值不能是 NaN"
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid(("kills", ">=", "a"))
    assert str(exc_info.value) == "指标 'kills' 的取值 0 与阈值 'a' 无法比较（>=）"

    # 短路：第 1 条已失败的点不再求第 2 条（第 1 点 first_kill_step 为 None，大小比较会报错）
    stateful = grid.filter_grid([("kills", ">=", 1), ("first_kill_step", ">=", 1)])
    assert tuple(id(p) for p in stateful.points) == (id(grid.points[1]), id(grid.points[2]))
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid([("first_kill_step", ">=", 1), ("kills", ">=", 1)])
    assert str(exc_info.value) == (
        "指标 'first_kill_step' 在该点为 None，只支持 == / !=，不能用 '>='"
    )

    # 链式 == 多条件；每次返回新对象、点按 id 复用
    chained = grid.filter_grid(("kills", ">=", 1)).filter_grid(("kills", "!=", 1))
    assert tuple(id(p) for p in chained.points) == (id(grid.points[2]),)
    assert chained.axis_values == {"lmkd.lowmem_min_oom_score": (200,)}
    assert chained is not grid
    with pytest.raises(ValueError) as exc_info:
        chained.filter_grid(("kills", "==", 1))
    assert str(exc_info.value) == "按指标条件 kills == 1 过滤后没有任何点（当前网格共 1 个点）"
    with pytest.raises(ValueError) as exc_info:
        grid.filter_grid(("no_such", "==", 1))
    assert str(exc_info.value) == "未知指标 'no_such'（可用 summary 字段、first_kill_step、kill_steps）"
    # 原网格 3 点未变
    assert len(grid) == 3
    assert grid.axis_values == {"lmkd.lowmem_min_oom_score": (0, 100, 200)}


# ---------------------------------------------------------------------------
# FP：合成 CostBenefitReport（4 轴）——轴元组属性收窄 + REPORT_FIELD_AXES 完备性
# ---------------------------------------------------------------------------


def _synthetic_cb_report() -> CostBenefitReport:
    axis_names = (
        CB_SOME_THRESHOLD_AXIS,
        CB_SWAP_COST_AXIS,
        CB_ZRAM_LIMIT_AXIS,
        CB_COMPRESS_RATIO_AXIS,
    )
    axis_values = {
        CB_SOME_THRESHOLD_AXIS: (6.0, 20.0),
        CB_SWAP_COST_AXIS: (0.0, 2.56),
        CB_ZRAM_LIMIT_AXIS: (0, 1_000),
        CB_COMPRESS_RATIO_AXIS: (2.0, 4.0),
    }
    combos = list(itertools.product(*(axis_values[name] for name in axis_names)))
    points = tuple(
        WhatIfPoint(params=dict(zip(axis_names, combo)), summary={"kills": 0})
        for combo in combos
    )
    rows = tuple(
        CostBenefitRow(
            some_threshold=some,
            swap_cost_some_per_mb=cost,
            peak_some=some * 10.0,
            swapped_kb=zram,
            backpressure_swapped_kb=zram // 2,
            reclaimed_file_kb=100,
            compress_ms=float(ratio),
            backpressure_compress_ms=float(ratio),
            kills=1 if cost > 0 else 0,
            backpressure_steps=2 if some >= 20.0 else 1,
            zram_limit_kb=zram,
            compress_ratio=ratio,
        )
        for some, cost, zram, ratio in combos
    )
    return CostBenefitReport(
        grid=WhatIfResult(axis_names=axis_names, axis_values=axis_values, points=points),
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        rows=rows,
        zram_limit_kb=(0, 1_000),
        compress_ratio=(2.0, 4.0),
    )


def test_filter_grid_synthetic_cost_benefit_report_axis_fields():
    report = _synthetic_cb_report()
    assert len(report) == 16
    # REPORT_FIELD_AXES 恰好覆盖报告除 grid / rows 外的全部 17 个轴元组字段；前 4 项与字段声明顺序一致
    assert set(CB_REPORT_FIELD_AXES) == {f.name for f in fields(CostBenefitReport)} - {
        "grid",
        "rows",
    }
    assert list(CB_REPORT_FIELD_AXES)[:4] == [
        "some_thresholds",
        "swap_cost_some_per_mb",
        "target_margin_kb",
        "zram_limit_kb",
    ]
    assert len(CB_REPORT_FIELD_AXES) == 17

    # 1) kills >= 1 → cost == 2.56 的 8 行（indices 4..7, 12..15），只收窄 swap_cost_some_per_mb
    sub = report.filter_grid(("kills", ">=", 1))
    assert isinstance(sub, CostBenefitReport) and sub is not report
    assert len(sub) == 8
    picked = (4, 5, 6, 7, 12, 13, 14, 15)
    assert [r.kills for r in sub.rows] == [1] * 8
    assert tuple(id(r) for r in sub.rows) == tuple(id(report.rows[i]) for i in picked)
    assert tuple(id(p) for p in sub.grid.points) == tuple(
        id(report.grid.points[i]) for i in picked
    )
    assert sub.some_thresholds == (6.0, 20.0)
    assert sub.swap_cost_some_per_mb == (2.56,)
    assert sub.zram_limit_kb == (0, 1_000)
    assert sub.compress_ratio == (2.0, 4.0)
    assert sub.target_margin_kb == ()
    assert sub.swap_in_page_kb == ()
    assert sub.swap_in_heat_decay == ()
    assert sub.zram_compress_order == ()
    assert sub.zram_compress_some_per_compress_ms == ()
    assert sub.grid.axis_names == report.grid.axis_names
    assert sub.grid.axis_values == {
        CB_SOME_THRESHOLD_AXIS: (6.0, 20.0),
        CB_SWAP_COST_AXIS: (2.56,),
        CB_ZRAM_LIMIT_AXIS: (0, 1_000),
        CB_COMPRESS_RATIO_AXIS: (2.0, 4.0),
    }
    # 原报告不变
    assert len(report) == 16
    assert report.swap_cost_some_per_mb == (0.0, 2.56)
    assert report.grid.axis_values[CB_SWAP_COST_AXIS] == (0.0, 2.56)

    # 2) zram_limit_kb == 1 000 → indices 2, 3, 6, 7, 10, 11, 14, 15；只收窄 zram_limit_kb 轴
    sub2 = report.filter_grid(("zram_limit_kb", "==", 1_000))
    picked2 = (2, 3, 6, 7, 10, 11, 14, 15)
    assert tuple(id(r) for r in sub2.rows) == tuple(id(report.rows[i]) for i in picked2)
    assert sub2.zram_limit_kb == (1_000,)
    assert sub2.some_thresholds == (6.0, 20.0)
    assert sub2.swap_cost_some_per_mb == (0.0, 2.56)
    assert sub2.compress_ratio == (2.0, 4.0)
    assert sub2.grid.axis_values == {
        CB_SOME_THRESHOLD_AXIS: (6.0, 20.0),
        CB_SWAP_COST_AXIS: (0.0, 2.56),
        CB_ZRAM_LIMIT_AXIS: (1_000,),
        CB_COMPRESS_RATIO_AXIS: (2.0, 4.0),
    }

    # 3) 子报告再链式 compress_ms >= 4.0 → ratio 4.0 的 4 行（3, 7, 11, 15）
    sub3 = sub2.filter_grid(("compress_ms", ">=", 4.0))
    assert tuple(id(r) for r in sub3.rows) == tuple(
        id(report.rows[i]) for i in (3, 7, 11, 15)
    )
    assert sub3.some_thresholds == (6.0, 20.0)
    assert sub3.swap_cost_some_per_mb == (0.0, 2.56)
    assert sub3.zram_limit_kb == (1_000,)
    assert sub3.compress_ratio == (4.0,)
    assert sub3.grid.axis_values == {
        CB_SOME_THRESHOLD_AXIS: (6.0, 20.0),
        CB_SWAP_COST_AXIS: (0.0, 2.56),
        CB_ZRAM_LIMIT_AXIS: (1_000,),
        CB_COMPRESS_RATIO_AXIS: (4.0,),
    }

    # 4) 三条 AND：ratio == 4.0、kills == 0、zram >= 1 → indices 3 / 11
    and_sub = report.filter_grid(
        [("compress_ratio", "==", 4.0), ("kills", "==", 0), ("zram_limit_kb", ">=", 1)]
    )
    assert tuple(id(r) for r in and_sub.rows) == (id(report.rows[3]), id(report.rows[11]))
    assert and_sub.some_thresholds == (6.0, 20.0)
    assert and_sub.swap_cost_some_per_mb == (0.0,)
    assert and_sub.zram_limit_kb == (1_000,)
    assert and_sub.compress_ratio == (4.0,)
    assert and_sub.grid.axis_values == {
        CB_SOME_THRESHOLD_AXIS: (6.0, 20.0),
        CB_SWAP_COST_AXIS: (0.0,),
        CB_ZRAM_LIMIT_AXIS: (1_000,),
        CB_COMPRESS_RATIO_AXIS: (4.0,),
    }

    # 5) peak_some >= 200.0 → some == 20.0 的 8 行；backpressure_steps == 1 → some == 6.0 的 8 行
    high_peak = report.filter_grid(("peak_some", ">=", 200.0))
    assert tuple(id(r) for r in high_peak.rows) == tuple(
        id(report.rows[i]) for i in range(8, 16)
    )
    assert high_peak.some_thresholds == (20.0,)
    assert high_peak.swap_cost_some_per_mb == (0.0, 2.56)
    assert high_peak.zram_limit_kb == (0, 1_000)
    assert high_peak.compress_ratio == (2.0, 4.0)
    bp1 = report.filter_grid(("backpressure_steps", "==", 1))
    assert len(bp1) == 8
    assert bp1.some_thresholds == (6.0,)

    # 6) total_reclaimed_kb（属性 = reclaimed 100 + swapped zram）>= 1 100 → zram 1 000 的 8 行
    total = report.filter_grid(("total_reclaimed_kb", ">=", 1_100))
    assert tuple(id(r) for r in total.rows) == tuple(
        id(report.rows[i]) for i in picked2
    )
    assert total.zram_limit_kb == (1_000,)
    assert total.some_thresholds == (6.0, 20.0)
    # 全保留：kills >= 0 → 16 行，轴值与原网格相同但仍是新对象
    everything = report.filter_grid(("kills", ">=", 0))
    assert len(everything) == 16 and everything is not report
    assert everything.some_thresholds == (6.0, 20.0)
    assert everything.grid.axis_values == report.grid.axis_values

    # 7) 报错：空结果 / 未知指标（含拿规范轴名当指标名）/ 非数值字段 / 空条件
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("kills", ">=", 2))
    assert str(exc_info.value) == "按指标条件 kills >= 2 过滤后没有任何行（当前报告共 16 行）"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("backpressure.some_threshold", "==", 6.0))
    assert str(exc_info.value) == "未知的 CostBenefitRow 指标 'backpressure.some_threshold'"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("zram_compress_order", "==", "adj"))
    assert str(exc_info.value) == "指标 'zram_compress_order' 不是数值: 'adj'"
    with pytest.raises(ValueError) as exc_info:
        sub3.filter_grid([])
    assert str(exc_info.value) == FILTER_GRID_NO_CONDITIONS
    assert len(report) == 16 and len(sub3) == 4


# ---------------------------------------------------------------------------
# FQ：合成 MemcgCostBenefitReport（3 轴）+ check_filter_where + 模块导出同一 MetricWhere
# ---------------------------------------------------------------------------


def _synthetic_memcg_cb_report() -> MemcgCostBenefitReport:
    group = "bg"
    axis_names = (
        f"group.{group}.high_kb",
        "memcg.zram_limit_kb",
        "memcg.compress_ratio",
    )
    axis_values = {
        "group.bg.high_kb": (0, 1_000),
        "memcg.zram_limit_kb": (0, 1_000),
        "memcg.compress_ratio": (2.0, 4.0),
    }
    combos = list(itertools.product(*(axis_values[name] for name in axis_names)))
    points = tuple(
        MemcgWhatIfPoint(params=dict(zip(axis_names, combo)), summary={})
        for combo in combos
    )
    rows = tuple(
        MemcgCostBenefitRow(
            high_kb=high,
            zram_limit_kb=zram,
            group_peak_usage_kb=2_400 - high // 4,
            free_floor_kb=2_700 + zram // 2,
            throttled_steps=1 if high else 0,
            high_events=2 if high else 0,
            reclaimed_file_kb=200 if high else 0,
            swapped_kb=zram // 4,
            compress_ms=0.0,
            swap_cost_some=0.0,
            psi_peak_some_avg10=30.0 if high else 0.0,
            oom_kills=0,
            zram_peak_kb=zram // 2,
            compress_ratio=ratio,
        )
        for high, zram, ratio in combos
    )
    return MemcgCostBenefitReport(
        group=group,
        grid=MemcgWhatIfResult(
            axis_names=axis_names, axis_values=axis_values, points=points
        ),
        high_kb=(0, 1_000),
        zram_limit_kb=(0, 1_000),
        rows=rows,
        compress_ratio=(2.0, 4.0),
    )


def test_filter_grid_synthetic_memcg_report_and_check_filter_where():
    report = _synthetic_memcg_cb_report()
    assert len(report) == 8
    # REPORT_FIELD_AXES 覆盖除 group / grid / rows / high_kb 外的 6 个轴元组字段；high_kb 由模板拼出
    assert set(MEMCG_CB_REPORT_FIELD_AXES) == {
        f.name for f in fields(MemcgCostBenefitReport)
    } - {"group", "grid", "rows", "high_kb"}
    assert len(MEMCG_CB_REPORT_FIELD_AXES) == 6

    # 1) throttled_steps >= 1 → high == 1 000 的 4 行（indices 4..7），只收窄 high_kb
    sub = report.filter_grid(("throttled_steps", ">=", 1))
    assert isinstance(sub, MemcgCostBenefitReport) and sub is not report
    assert len(sub) == 4
    assert sub.group == "bg"
    assert tuple(id(r) for r in sub.rows) == tuple(id(report.rows[i]) for i in range(4, 8))
    assert tuple(id(p) for p in sub.grid.points) == tuple(
        id(report.grid.points[i]) for i in range(4, 8)
    )
    assert sub.high_kb == (1_000,)
    assert sub.zram_limit_kb == (0, 1_000)
    assert sub.compress_ratio == (2.0, 4.0)
    assert sub.compress_ms_per_mb == ()
    assert sub.swap_in_kb_per_group_per_step == ()
    assert sub.swap_in_decompress_ms_per_mb == ()
    assert sub.swap_in_cost_some_per_mb == ()
    assert sub.axis_names == (
        "group.bg.high_kb",
        "memcg.zram_limit_kb",
        "memcg.compress_ratio",
    )
    assert sub.grid.axis_values == {
        "group.bg.high_kb": (1_000,),
        "memcg.zram_limit_kb": (0, 1_000),
        "memcg.compress_ratio": (2.0, 4.0),
    }
    # 原报告不变
    assert len(report) == 8
    assert report.high_kb == (0, 1_000)
    assert report.grid.axis_values["group.bg.high_kb"] == (0, 1_000)

    # 2) free_floor_kb >= 3 200 → zram == 1 000 的 4 行（indices 2, 3, 6, 7）
    sub2 = report.filter_grid(("free_floor_kb", ">=", 3_200))
    assert tuple(id(r) for r in sub2.rows) == (
        id(report.rows[2]),
        id(report.rows[3]),
        id(report.rows[6]),
        id(report.rows[7]),
    )
    assert sub2.high_kb == (0, 1_000)
    assert sub2.zram_limit_kb == (1_000,)
    assert sub2.compress_ratio == (2.0, 4.0)
    assert sub2.grid.axis_values == {
        "group.bg.high_kb": (0, 1_000),
        "memcg.zram_limit_kb": (1_000,),
        "memcg.compress_ratio": (2.0, 4.0),
    }

    # 3) 多条 AND：throttled_steps >= 1 且 free_floor_kb >= 3 200 → indices 6 / 7
    both = report.filter_grid(
        [("throttled_steps", ">=", 1), ("free_floor_kb", ">=", 3_200)]
    )
    assert tuple(id(r) for r in both.rows) == (id(report.rows[6]), id(report.rows[7]))
    assert both.high_kb == (1_000,)
    assert both.zram_limit_kb == (1_000,)
    assert both.compress_ratio == (2.0, 4.0)

    # 4) 再链式 compress_ratio == 4.0 → 只剩 index 7（high 1 000 / zram 1 000 / ratio 4.0）
    only = both.filter_grid(("compress_ratio", "==", 4.0))
    assert len(only) == 1
    assert tuple(id(r) for r in only.rows) == (id(report.rows[7]),)
    assert only.high_kb == (1_000,)
    assert only.zram_limit_kb == (1_000,)
    assert only.compress_ratio == (4.0,)
    assert only.grid.axis_values == {
        "group.bg.high_kb": (1_000,),
        "memcg.zram_limit_kb": (1_000,),
        "memcg.compress_ratio": (4.0,),
    }
    assert only.find(1_000, 1_000, compress_ratio=4.0) is report.rows[7]
    assert only.pareto() == [report.rows[7]]
    assert only.score({"free_floor_kb": 1.0}) == [(report.rows[7], 0.0)]

    # 5) 其余指标：high_kb == 0 → indices 0..3；total_reclaimed_kb >= 450 → indices 6 / 7
    zero_high = report.filter_grid(("high_kb", "==", 0))
    assert tuple(id(r) for r in zero_high.rows) == tuple(
        id(report.rows[i]) for i in range(4)
    )
    assert zero_high.high_kb == (0,)
    assert zero_high.zram_limit_kb == (0, 1_000)
    assert zero_high.compress_ratio == (2.0, 4.0)
    reclaimed = report.filter_grid(("total_reclaimed_kb", ">=", 450))
    assert tuple(id(r) for r in reclaimed.rows) == (id(report.rows[6]), id(report.rows[7]))
    assert reclaimed.high_kb == (1_000,)
    assert reclaimed.zram_limit_kb == (1_000,)
    assert reclaimed.compress_ratio == (2.0, 4.0)
    # 全保留：zram_limit_kb >= 0 → 8 行，轴值不变但仍是新对象
    all8 = report.filter_grid(("zram_limit_kb", ">=", 0))
    assert len(all8) == 8 and all8 is not report
    assert all8.grid.axis_values == report.grid.axis_values

    # 6) 报错：空结果 / 未知指标 / 空条件
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("oom_kills", ">=", 1))
    assert str(exc_info.value) == "按指标条件 oom_kills >= 1 过滤后没有任何行（当前报告共 8 行）"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("high_kb", "==", 999))
    assert str(exc_info.value) == "按指标条件 high_kb == 999 过滤后没有任何行（当前报告共 8 行）"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("first_oom_kill_step", "==", None))
    assert str(exc_info.value) == "未知的 MemcgCostBenefitRow 指标 'first_oom_kill_step'"
    with pytest.raises(ValueError) as exc_info:
        report.filter_grid(("group.bg.high_kb", "==", 0))
    assert str(exc_info.value) == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    with pytest.raises(ValueError) as exc_info:
        only.filter_grid(())
    assert str(exc_info.value) == FILTER_GRID_NO_CONDITIONS
    assert len(report) == 8 and len(only) == 1

    # 7) check_filter_where 直接校验：非空归一成 MetricWhere 元组；空 → 统一文案；透传格式报错
    assert check_filter_where(MetricWhere("kills", ">=", 1)) == (MetricWhere("kills", ">=", 1),)
    assert check_filter_where(("kills", ">=", 1)) == (MetricWhere("kills", ">=", 1),)
    assert check_filter_where(["kills", ">=", 1]) == (MetricWhere("kills", ">=", 1),)
    assert check_filter_where({"metric": "kills", "op": ">=", "value": 1}) == (
        MetricWhere("kills", ">=", 1),
    )
    assert check_filter_where(
        [("kills", ">=", 1), {"metric": "flag", "op": "==", "value": None}]
    ) == (MetricWhere("kills", ">=", 1), MetricWhere("flag", "==", None))
    assert check_filter_where(c for c in [("kills", ">=", 1)]) == (
        MetricWhere("kills", ">=", 1),
    )
    assert FILTER_GRID_NO_CONDITIONS == "filter_grid 至少需要一个指标条件（where）"
    for empty in (None, [], (), set(), iter(()), (x for x in ())):
        with pytest.raises(ValueError) as exc_info:
            check_filter_where(empty)
        assert str(exc_info.value) == FILTER_GRID_NO_CONDITIONS
    with pytest.raises(ValueError) as exc_info:
        check_filter_where("kills")
    assert "不支持" in str(exc_info.value)
    with pytest.raises(ValueError) as exc_info:
        check_filter_where({"metric": "kills", "op": ">="})
    assert "metric / op / value" in str(exc_info.value)

    # 8) 四个新接入模块都导出同一个 MetricWhere（与 memcg_global_filter.MetricWhere 同一对象），
    #    且各结果类实例方法都接受 MetricWhere 与三元组两种写法
    for mod in (
        memcg_whatif_mod,
        lmkd_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
    ):
        assert mod.MetricWhere is MetricWhere
    assert MetricWhere("kills", ">=", 1) == MetricWhere("kills", ">=", 1)
    # 用 MetricWhere 实例过滤与三元组过滤逐 id 一致（合成报告侧）
    via_where = report.filter_grid(MetricWhere("throttled_steps", ">=", 1))
    assert tuple(id(r) for r in via_where.rows) == tuple(id(r) for r in sub.rows)
