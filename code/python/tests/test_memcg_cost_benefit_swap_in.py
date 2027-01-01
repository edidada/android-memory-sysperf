"""cgroup v2 代价-收益账本接入换入（swap-in）代价（`memcg_cost_benefit.py`，knowledge/04 第 4.7 节）测试。

覆盖：
- 走查 W：走查 U（组内换入抖动）× `memcg.swap_in_kb_per_group_per_step ∈ {0, 100, 300}` 3 点账本（全字段手算）、
  `find` / `pareto` / `score` 与 `grid.marginal`；
- 走查 X：走查 V（换入预算截断 + 成员顺序）× `memcg.swap_in_decompress_ms_per_mb ∈ {0.0, 5.12}` ×
  `memcg.swap_in_cost_some_per_mb ∈ {0.0, 2.56}` 4 点账本、`total_swap_ms`、`find` / `score` / 确定性；
- 走查 Y：`group.app.high_kb ∈ {0, 1 000}` × `memcg.swap_in_kb_per_group_per_step ∈ {0, 300}` 2 × 2 权衡
  （不设 high vs 设 high + 换入预算：free 底 +50 换来 1 → 3 次 high 事件、some 峰值 0 → 45.0、`swap_in_kb` 200）；
- 不扫换入轴时 3 个快照取 `config` 基准值（开启 / 默认预算 0 两档）、`total_swap_ms` 指标可进 `score`、
  空序列 / 负值非法组合 / `max_points` 校验。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_cost_benefit import (
    PARETO_METRICS,
    MemcgCostBenefitReport,
    MemcgCostBenefitRow,
    run_memcg_cost_benefit_scan,
)

# ---------------------------------------------------------------------------
# 走查 U 场景（与 test_memcg_swap_in.py 同口径）：app high=1 000，成员 app_cache 601（anon 800，CACHED）
# ---------------------------------------------------------------------------


def _u_groups():
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=0)]


def _u_members():
    return [MemcgMember("app_cache", 601, "app", 900, anon_kb=800, state=CACHED)]


def _u_config():
    return MemcgConfig(zram_limit_kb=600, compress_ratio=2.0)


U_STEPS = [
    (0, [MemcgCharge(601, anon_kb=300)]),
    (1_000, []),
    (2_000, []),
]


# ---------------------------------------------------------------------------
# 走查 V 场景（与 test_memcg_swap_in.py 同口径）：app 无限额，3 个 cached 成员在 zram 里 + 1 个 active
# ---------------------------------------------------------------------------


def _v_groups():
    return [MemcgGroupConfig("app", high_kb=0, max_kb=0)]


def _v_members():
    return [
        MemcgMember(
            "app_a", 701, "app", 900, anon_kb=200, state=CACHED, swapped_kb=600, zram_kb=300
        ),
        MemcgMember(
            "app_b", 702, "app", 900, anon_kb=100, state=CACHED, swapped_kb=300, zram_kb=150
        ),
        MemcgMember(
            "app_c", 703, "app", 500, anon_kb=0, state=CACHED, swapped_kb=200, zram_kb=100
        ),
        MemcgMember("app_ui", 704, "app", 300, anon_kb=500, state=ACTIVE),
    ]


def _v_config():
    return MemcgConfig(
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        swap_in_kb_per_group_per_step=400,
        swap_in_decompress_ms_per_mb=5.12,
        swap_in_cost_some_per_mb=2.56,
    )


V_STEPS = [
    (0, []),
    (1_000, []),
    (2_000, []),
    (3_000, []),
]


# ---------------------------------------------------------------------------
# 走查 W：走查 U × 换入预算轴 {0, 100, 300}（3 点）
# ---------------------------------------------------------------------------


def _walk_w_report():
    return run_memcg_cost_benefit_scan(
        _u_groups(),
        _u_members,
        U_STEPS,
        group="app",
        high_kb=(1_000,),
        zram_limit_kb=(600,),
        swap_in_kb_per_group_per_step=(0, 100, 300),
        config=_u_config(),
        free_kb=3_000,
    )


# 每行：(预算, 组峰值, free 底, 节流步, high 事件, 回收文件页, 换出, compress_ms, swap_cost_some,
#        some 峰值, oom_kills, zram_peak, swap_in_kb, swap_in_ms, swap_in_cost_some, total_swap_ms)
WALK_W_ROWS = [
    (0, 1_100, 2_750, 0, 1, 0, 100, 0.0, 0.0, 15.0, 0, 50, 0, 0.0, 0.0, 0.0),
    (100, 1_100, 2_750, 0, 3, 0, 300, 0.0, 0.0, 45.0, 0, 50, 200, 0.0, 0.0, 0.0),
    (300, 1_100, 2_750, 0, 3, 0, 300, 0.0, 0.0, 45.0, 0, 50, 200, 0.0, 0.0, 0.0),
]


def test_walkthrough_w_budget_axis_rows_and_find():
    report = _walk_w_report()
    assert isinstance(report, MemcgCostBenefitReport)
    assert len(report) == 3
    assert report.group == "app"
    assert report.high_kb == (1_000,)
    assert report.zram_limit_kb == (600,)
    assert report.compress_ms_per_mb == () and report.compress_ratio == ()
    assert report.swap_in_kb_per_group_per_step == (0, 100, 300)
    assert report.swap_in_decompress_ms_per_mb == ()
    assert report.swap_in_cost_some_per_mb == ()
    assert report.axis_names == (
        "group.app.high_kb",
        "memcg.zram_limit_kb",
        "memcg.swap_in_kb_per_group_per_step",
    )
    assert PARETO_METRICS == (
        "group_peak_usage_kb",
        "throttled_steps",
        "compress_ms",
    )
    got = [
        (
            r.swap_in_kb_per_group_per_step,
            r.group_peak_usage_kb,
            r.free_floor_kb,
            r.throttled_steps,
            r.high_events,
            r.reclaimed_file_kb,
            r.swapped_kb,
            r.compress_ms,
            r.swap_cost_some,
            r.psi_peak_some_avg10,
            r.oom_kills,
            r.zram_peak_kb,
            r.swap_in_kb,
            r.swap_in_ms,
            r.swap_in_cost_some,
            r.total_swap_ms,
        )
        for r in report.rows
    ]
    assert got == WALK_W_ROWS
    # 未扫的代价 / 配置轴快照取 base 配置；total_reclaimed_kb = 文件页 + 换出
    assert all(
        (r.compress_ms_per_mb, r.compress_ratio) == (0.0, 2.0)
        and (r.swap_in_decompress_ms_per_mb, r.swap_in_cost_some_per_mb) == (0.0, 0.0)
        for r in report.rows
    )
    assert [r.total_reclaimed_kb for r in report.rows] == [100, 300, 300]

    # find：三个轴全给才唯一；预算轴取值不存在 KeyError
    row = report.find(1_000, 600, swap_in_kb_per_group_per_step=100)
    assert (row.swap_in_kb, row.high_events, row.psi_peak_some_avg10) == (200, 3, 45.0)
    assert report.find(1_000, 600, swap_in_kb_per_group_per_step=0).high_events == 1
    with pytest.raises(ValueError, match="请补全其余轴"):
        report.find(1_000, 600)
    with pytest.raises(KeyError):
        report.find(1_000, 600, swap_in_kb_per_group_per_step=50)
    with pytest.raises(KeyError):
        report.find(999, 600, swap_in_kb_per_group_per_step=0)

    # grid 仍可做公共查询层汇总：与 test_memcg_swap_in.py 的 what-if 断言同口径
    assert report.grid.values("group.app.swap_in_kb") == [0, 200, 200]
    assert report.grid.values("group.app.high_events") == [1, 3, 3]
    assert report.grid.values("group.app.swapped_kb") == [100, 300, 300]
    assert report.grid.values("group.app.psi_some_avg10") == [3.75, 45.0, 45.0]
    assert report.grid.values("group.app.psi_full_avg10") == [0.0, 24.0, 24.0]
    assert report.grid.values("swap_in_kb_total") == [0, 200, 200]
    assert report.grid.marginal(
        "memcg.swap_in_kb_per_group_per_step", "group.app.high_events"
    ) == {0: 1.0, 100: 3.0, 300: 3.0}
    assert report.grid.marginal(
        "memcg.swap_in_kb_per_group_per_step", "swap_in_kb_total"
    ) == {0: 0.0, 100: 200.0, 300: 200.0}
    assert report.grid.marginal(
        "memcg.swap_in_kb_per_group_per_step", "swap_in_ms_total"
    ) == {0: 0.0, 100: 0.0, 300: 0.0}
    # 预算 100 kB 已把可换回的页换完 → 100 与 300 两点除轴快照外逐字段相同，主效应在 0 → 100 处跳变
    r100, r300 = report.rows[1], report.rows[2]
    assert (r100.group_peak_usage_kb, r100.free_floor_kb, r100.throttled_steps) == (
        r300.group_peak_usage_kb,
        r300.free_floor_kb,
        r300.throttled_steps,
    )
    assert (r100.high_events, r100.reclaimed_file_kb, r100.swapped_kb) == (
        r300.high_events,
        r300.reclaimed_file_kb,
        r300.swapped_kb,
    )
    assert (r100.psi_peak_some_avg10, r100.zram_peak_kb) == (
        r300.psi_peak_some_avg10,
        r300.zram_peak_kb,
    )
    assert (r100.swap_in_kb, r100.swap_in_ms, r100.swap_in_cost_some) == (
        r300.swap_in_kb,
        r300.swap_in_ms,
        r300.swap_in_cost_some,
    )


def test_walkthrough_w_pareto_and_score():
    report = _walk_w_report()

    # 默认三指标（组峰值 / 节流步 / 压缩耗时）三点向量完全相同 (1 100, 0, 0.0) → 只留最先出现的预算 0 行
    front = report.pareto()
    assert [r.swap_in_kb_per_group_per_step for r in front] == [0]
    # 抖动代价：预算 0 行 high 事件 1、some 峰值 15.0，支配预算 100 / 300 行（3、45.0）
    front_events = report.pareto(("high_events", "psi_peak_some_avg10"))
    assert [r.swap_in_kb_per_group_per_step for r in front_events] == [0]
    # 换入三指标（swap_in_kb / swap_in_ms / swap_in_cost_some）：预算 0 行 (0, 0.0, 0.0) 支配其余两点
    front_swap_in = report.pareto(("swap_in_kb", "swap_in_ms", "swap_in_cost_some"))
    assert [r.swap_in_kb_per_group_per_step for r in front_swap_in] == [0]
    # 收益最大化视角：swapped_kb 越大代表换出越多（「收益」），与 some 峰值（代价）权衡
    front_benefit = report.pareto(
        ("psi_peak_some_avg10", "swapped_kb"), maximize=("swapped_kb",)
    )
    assert [r.swap_in_kb_per_group_per_step for r in front_benefit] == [0, 100]

    # score：some 峰值（越小越好，span = 45.0 − 15.0 = 30.0）
    ranked = report.score({"psi_peak_some_avg10": 1.0})
    assert [score for _, score in ranked] == [0.0, 1.0, 1.0]
    assert [r.swap_in_kb_per_group_per_step for r, _ in ranked] == [0, 100, 300]
    # score：swap_in_kb（span = 200）→ 预算 0 为 0.0，100 / 300 为 1.0
    ranked_in = report.score({"swap_in_kb": 1.0})
    assert [score for _, score in ranked_in] == [0.0, 1.0, 1.0]
    # 校验（公共查询层报错文案不变）
    with pytest.raises(ValueError, match="未知的 MemcgCostBenefitRow 指标"):
        report.score({"nope": 1.0})
    with pytest.raises(ValueError, match="maximize"):
        report.pareto(("psi_peak_some_avg10",), maximize=("high_events",))


# ---------------------------------------------------------------------------
# 走查 X：走查 V × 解压耗时轴 × some 代价轴（2 × 2 = 4 点）
# ---------------------------------------------------------------------------


def _walk_x_report():
    return run_memcg_cost_benefit_scan(
        _v_groups(),
        _v_members,
        V_STEPS,
        group="app",
        high_kb=(0,),
        zram_limit_kb=(2_000,),
        swap_in_decompress_ms_per_mb=(0.0, 5.12),
        swap_in_cost_some_per_mb=(0.0, 2.56),
        config=_v_config(),
        free_kb=4_000,
    )


# 每行：(解压系数, some 系数, 组峰值, free 底, some 峰值, zram_peak, swap_in_kb, swap_in_ms, swap_in_cost_some, total_swap_ms)
WALK_X_ROWS = [
    (0.0, 0.0, 1_900, 3_450, 0.0, 550, 1_100, 0.0, 0.0, 0.0),
    (0.0, 2.56, 1_900, 3_450, 1.5, 550, 1_100, 0.0, 2.75, 0.0),
    (5.12, 0.0, 1_900, 3_450, 0.0, 550, 1_100, 5.5, 0.0, 5.5),
    (5.12, 2.56, 1_900, 3_450, 1.5, 550, 1_100, 5.5, 2.75, 5.5),
]


def test_walkthrough_x_swap_in_cost_axes():
    report = _walk_x_report()
    assert len(report) == 4
    assert report.axis_names == (
        "group.app.high_kb",
        "memcg.zram_limit_kb",
        "memcg.swap_in_decompress_ms_per_mb",
        "memcg.swap_in_cost_some_per_mb",
    )
    assert report.swap_in_kb_per_group_per_step == ()
    assert report.swap_in_decompress_ms_per_mb == (0.0, 5.12)
    assert report.swap_in_cost_some_per_mb == (0.0, 2.56)
    got = [
        (
            r.swap_in_decompress_ms_per_mb,
            r.swap_in_cost_some_per_mb,
            r.group_peak_usage_kb,
            r.free_floor_kb,
            r.psi_peak_some_avg10,
            r.zram_peak_kb,
            r.swap_in_kb,
            r.swap_in_ms,
            r.swap_in_cost_some,
            r.total_swap_ms,
        )
        for r in report.rows
    ]
    assert got == WALK_X_ROWS
    # 换入代价轴不动内存账面：峰值 / free 底 / zram_peak / 换入量四行相同，且无换出代价
    assert all(
        (r.throttled_steps, r.high_events, r.reclaimed_file_kb, r.swapped_kb) == (0, 0, 0, 0)
        and (r.compress_ms, r.swap_cost_some, r.oom_kills) == (0.0, 0.0, 0)
        and r.total_reclaimed_kb == 0
        for r in report.rows
    )
    # 未扫的换入预算快照取 base 配置 400；未扫的压缩轴回退 base（0.0 / 2.0）
    assert all(
        (r.swap_in_kb_per_group_per_step, r.compress_ms_per_mb, r.compress_ratio)
        == (400, 0.0, 2.0)
        for r in report.rows
    )

    # find：只给必备轴 → 4 行匹配；给一个代价轴 → 仍 2 行；两个都给 → 唯一
    with pytest.raises(ValueError, match="请补全其余轴"):
        report.find(0, 2_000)
    with pytest.raises(ValueError, match="请补全其余轴"):
        report.find(0, 2_000, swap_in_decompress_ms_per_mb=5.12)
    both = report.find(
        0, 2_000, swap_in_decompress_ms_per_mb=5.12, swap_in_cost_some_per_mb=2.56
    )
    assert (both.swap_in_ms, both.swap_in_cost_some, both.psi_peak_some_avg10) == (
        5.5,
        2.75,
        1.5,
    )
    decompress_only = report.find(
        0, 2_000, swap_in_decompress_ms_per_mb=5.12, swap_in_cost_some_per_mb=0.0
    )
    assert (decompress_only.swap_in_ms, decompress_only.swap_in_cost_some) == (5.5, 0.0)
    assert decompress_only.psi_peak_some_avg10 == 0.0
    with pytest.raises(KeyError):
        report.find(
            0, 2_000, swap_in_decompress_ms_per_mb=1.0, swap_in_cost_some_per_mb=0.0
        )
    with pytest.raises(KeyError):
        report.find(
            1_000, 2_000, swap_in_decompress_ms_per_mb=5.12, swap_in_cost_some_per_mb=2.56
        )

    # 换入代价三指标（swap_in_kb / swap_in_ms / swap_in_cost_some / total_swap_ms）直接进 score / pareto
    ranked = report.score({"swap_in_ms": 1.0, "swap_in_cost_some": 1.0})
    assert [score for _, score in ranked] == [0.0, 1.0, 1.0, 2.0]
    assert [
        (r.swap_in_decompress_ms_per_mb, r.swap_in_cost_some_per_mb) for r, _ in ranked
    ] == [(0.0, 0.0), (0.0, 2.56), (5.12, 0.0), (5.12, 2.56)]
    ranked_total = report.score({"total_swap_ms": 1.0})
    assert [score for _, score in ranked_total] == [0.0, 0.0, 1.0, 1.0]
    front = report.pareto(("swap_in_ms", "swap_in_cost_some"))
    assert [
        (r.swap_in_decompress_ms_per_mb, r.swap_in_cost_some_per_mb) for r in front
    ] == [(0.0, 0.0)]

    # 确定性：同参数扫两遍逐行相同
    again = _walk_x_report()
    assert again.rows == report.rows
    assert again.grid.points == report.grid.points


# ---------------------------------------------------------------------------
# 走查 Y：high_kb ∈ {0, 1 000} × 换入预算 ∈ {0, 300}（2 × 2 = 4 点）
# ---------------------------------------------------------------------------


def _walk_y_report():
    return run_memcg_cost_benefit_scan(
        _u_groups(),
        _u_members,
        U_STEPS,
        group="app",
        high_kb=(0, 1_000),
        zram_limit_kb=(600,),
        swap_in_kb_per_group_per_step=(0, 300),
        config=_u_config(),
        free_kb=3_000,
    )


# 每行：(high_kb, 预算, 组峰值, free 底, 节流步, high 事件, 换出, some 峰值, zram_peak, swap_in_kb)
WALK_Y_ROWS = [
    (0, 0, 1_100, 2_700, 0, 0, 0, 0.0, 0, 0),
    (0, 300, 1_100, 2_700, 0, 0, 0, 0.0, 0, 0),
    (1_000, 0, 1_100, 2_750, 0, 1, 100, 15.0, 50, 0),
    (1_000, 300, 1_100, 2_750, 0, 3, 300, 45.0, 50, 200),
]


def test_walkthrough_y_limit_vs_swap_in_budget_tradeoff():
    report = _walk_y_report()
    assert len(report) == 4
    assert report.axis_names == (
        "group.app.high_kb",
        "memcg.zram_limit_kb",
        "memcg.swap_in_kb_per_group_per_step",
    )
    assert report.high_kb == (0, 1_000)
    assert report.zram_limit_kb == (600,)
    assert report.swap_in_kb_per_group_per_step == (0, 300)
    got = [
        (
            r.high_kb,
            r.swap_in_kb_per_group_per_step,
            r.group_peak_usage_kb,
            r.free_floor_kb,
            r.throttled_steps,
            r.high_events,
            r.swapped_kb,
            r.psi_peak_some_avg10,
            r.zram_peak_kb,
            r.swap_in_kb,
        )
        for r in report.rows
    ]
    assert got == WALK_Y_ROWS
    assert [r.total_reclaimed_kb for r in report.rows] == [0, 0, 100, 300]
    assert all(
        (r.compress_ms, r.swap_cost_some, r.swap_in_ms, r.swap_in_cost_some, r.total_swap_ms)
        == (0.0, 0.0, 0.0, 0.0, 0.0)
        and (r.reclaimed_file_kb, r.oom_kills) == (0, 0)
        for r in report.rows
    )

    # 读表：不设 high 两行完全等价（预算 300 无 zram 可换回，charge 后不超限 → 零事件 / 零 PSI）；
    # 设 high=1 000 换出 100 → free 底 +50（2 700 → 2 750）；再给预算 300 只多抖出 200 次换入 / 300 kB 换出，
    # free 底不变（2 750），代价是 high 事件 1 → 3、some 峰值 15.0 → 45.0 —— 收益（free 底）在 1 000 / 0 处已经拿满。
    assert report.rows[0].swap_in_kb == report.rows[1].swap_in_kb == 0
    assert report.rows[0].free_floor_kb == report.rows[1].free_floor_kb == 2_700
    assert report.rows[2].free_floor_kb == report.rows[3].free_floor_kb == 2_750

    # grid 主效应：high 轴只动 free 底；预算轴只动 some 峰值与 high 事件（2 个 high 取均值）
    assert report.grid.marginal("group.app.high_kb", "free_floor_kb") == {
        0: 2_700.0,
        1_000: 2_750.0,
    }
    assert report.grid.marginal(
        "memcg.swap_in_kb_per_group_per_step", "group.app.psi_peak_some_avg10"
    ) == {0: 7.5, 300: 22.5}
    assert report.grid.marginal(
        "memcg.swap_in_kb_per_group_per_step", "group.app.high_events"
    ) == {0: 0.5, 300: 1.5}
    assert report.grid.pivot(
        "group.app.high_kb",
        "memcg.swap_in_kb_per_group_per_step",
        "group.app.high_events",
    ) == {
        (0, 0): 0.0,
        (0, 300): 0.0,
        (1_000, 0): 1.0,
        (1_000, 300): 3.0,
    }

    # 帕累托（some 峰值越小越好 × free 底越大越好）：不设 high（0.0, 2 700）与 high=1 000 + 预算 0（15.0, 2 750）
    front = report.pareto(
        ("psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",)
    )
    assert [
        (r.high_kb, r.swap_in_kb_per_group_per_step) for r in front
    ] == [(0, 0), (1_000, 0)]
    # 默认三指标（组峰值 / 节流 / 压缩耗时）四行向量相同 → 只留第一行
    assert [
        (r.high_kb, r.swap_in_kb_per_group_per_step) for r in report.pareto()
    ] == [(0, 0)]

    # score：some 峰值（span 45.0）→ 0.0 / 0.0 / 0.333333 / 1.0
    ranked = report.score({"psi_peak_some_avg10": 1.0})
    assert [score for _, score in ranked] == [0.0, 0.0, 0.333333, 1.0]
    assert [
        (r.high_kb, r.swap_in_kb_per_group_per_step) for r, _ in ranked
    ] == [(0, 0), (0, 300), (1_000, 0), (1_000, 300)]
    # score：free 底最大化（span 50）→ 不设 high 两行 0.0、设 high 两行 1.0
    ranked_free = report.score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))
    assert [score for _, score in ranked_free] == [0.0, 0.0, 1.0, 1.0]
    # score：some 峰值 + free 底（maximize）联合：span 45.0 / 50
    #   不设 high 两行 some 0.0 + free 最差 1.0 = 1.0；high=1 000 + 预算 0：15/45 = 0.333333 + free 最优 0.0 = 0.333333；
    #   high=1 000 + 预算 300：1.0 + 0.0 = 1.0 → 稳定排序后 (1 000, 0) 排第一、其余三行 1.0 按网格顺序
    ranked_both = report.score(
        {"psi_peak_some_avg10": 1.0, "free_floor_kb": 1.0},
        maximize=("free_floor_kb",),
    )
    assert [score for _, score in ranked_both] == [0.333333, 1.0, 1.0, 1.0]
    assert [
        (r.high_kb, r.swap_in_kb_per_group_per_step) for r, _ in ranked_both
    ] == [(1_000, 0), (0, 0), (0, 300), (1_000, 300)]
    # find：轴全给唯一
    row = report.find(1_000, 600, swap_in_kb_per_group_per_step=300)
    assert (row.high_events, row.psi_peak_some_avg10, row.swap_in_kb) == (3, 45.0, 200)
    with pytest.raises(ValueError, match="请补全其余轴"):
        report.find(1_000, 600)


# ---------------------------------------------------------------------------
# 不扫换入轴：快照取 base 配置；默认预算 0 时换入指标全 0；total_swap_ms 进 score
# ---------------------------------------------------------------------------


def test_rows_snapshot_swap_in_axes_from_base_config():
    report = run_memcg_cost_benefit_scan(
        _v_groups(),
        _v_members,
        V_STEPS,
        group="app",
        high_kb=(0,),
        zram_limit_kb=(2_000,),
        config=_v_config(),
        free_kb=4_000,
    )
    assert len(report) == 1
    assert report.axis_names == ("group.app.high_kb", "memcg.zram_limit_kb")
    assert report.swap_in_kb_per_group_per_step == ()
    assert report.swap_in_decompress_ms_per_mb == ()
    assert report.swap_in_cost_some_per_mb == ()
    row = report.rows[0]
    # 快照取 base 配置；指标取回放 summary（同走查 V：换入 1 100 / 5.5 ms / 2.75 点、some 峰值 1.5）
    assert (
        row.swap_in_kb_per_group_per_step,
        row.swap_in_decompress_ms_per_mb,
        row.swap_in_cost_some_per_mb,
    ) == (400, 5.12, 2.56)
    assert (row.swap_in_kb, row.swap_in_ms, row.swap_in_cost_some) == (1_100, 5.5, 2.75)
    assert (row.total_swap_ms, row.total_reclaimed_kb) == (5.5, 0)
    assert (row.psi_peak_some_avg10, row.group_peak_usage_kb, row.free_floor_kb) == (
        1.5,
        1_900,
        3_450,
    )
    assert (row.zram_peak_kb, row.swapped_kb, row.high_events) == (550, 0, 0)
    # 单点报告：所有指标 span = 0 → score 恒 0.0；total_swap_ms 是已登记的指标名
    ranked = report.score({"total_swap_ms": 1.0})
    assert len(ranked) == 1 and ranked[0][1] == 0.0

    # 默认配置（换入预算 0）：不换入 → 组占用停在初始常驻 800、free 4 000、zram_peak 550
    report0 = run_memcg_cost_benefit_scan(
        _v_groups(),
        _v_members,
        V_STEPS,
        group="app",
        high_kb=(0,),
        zram_limit_kb=(2_000,),
        config=MemcgConfig(zram_limit_kb=2_000, compress_ratio=2.0),
        free_kb=4_000,
    )
    row0 = report0.rows[0]
    assert (
        row0.swap_in_kb_per_group_per_step,
        row0.swap_in_decompress_ms_per_mb,
        row0.swap_in_cost_some_per_mb,
    ) == (0, 0.0, 0.0)
    assert (
        row0.swap_in_kb,
        row0.swap_in_ms,
        row0.swap_in_cost_some,
        row0.total_swap_ms,
    ) == (0, 0.0, 0.0, 0.0)
    assert (
        row0.group_peak_usage_kb,
        row0.free_floor_kb,
        row0.psi_peak_some_avg10,
    ) == (800, 4_000, 0.0)
    assert (row0.zram_peak_kb, row0.high_events, row0.oom_kills, row0.swapped_kb) == (
        550,
        0,
        0,
        0,
    )
    assert [r.total_reclaimed_kb for r in report0.pareto(("swap_in_ms", "swap_in_cost_some"))] == [0]


def test_row_total_swap_ms_sums_compress_and_swap_in():
    row = MemcgCostBenefitRow(
        high_kb=1_000,
        zram_limit_kb=600,
        group_peak_usage_kb=1_100,
        free_floor_kb=2_750,
        throttled_steps=0,
        high_events=3,
        reclaimed_file_kb=0,
        swapped_kb=300,
        compress_ms=2.5,
        swap_cost_some=1.25,
        psi_peak_some_avg10=45.0,
        oom_kills=0,
        zram_peak_kb=50,
        swap_in_kb=200,
        swap_in_ms=1.0,
    )
    assert row.total_swap_ms == 3.5
    assert row.total_reclaimed_kb == 300
    # 默认值：未给的换入快照 / 代价字段为 0
    assert (row.swap_in_cost_some, row.swap_in_decompress_ms_per_mb) == (0.0, 0.0)
    assert (row.swap_in_kb_per_group_per_step, row.swap_in_cost_some_per_mb) == (0, 0.0)


# ---------------------------------------------------------------------------
# 扫描参数校验（空序列 / 负值非法组合 / max_points）
# ---------------------------------------------------------------------------


def test_scan_swap_in_axis_validation():
    base_kwargs = dict(group="app", config=_u_config(), free_kb=3_000)
    for kw in (
        {"swap_in_kb_per_group_per_step": ()},
        {"swap_in_decompress_ms_per_mb": ()},
        {"swap_in_cost_some_per_mb": ()},
    ):
        name = next(iter(kw))
        with pytest.raises(ValueError, match=f"{name} 不能为空"):
            run_memcg_cost_benefit_scan(
                _u_groups(), _u_members, U_STEPS, **base_kwargs, **kw
            )
    # 负预算 / 负系数经 apply_axes → MemcgConfig 校验报错，被网格包成「参数组合 ... 非法」
    for kw in (
        {"swap_in_kb_per_group_per_step": (-1,)},
        {"swap_in_decompress_ms_per_mb": (-0.5,)},
        {"swap_in_cost_some_per_mb": (-2.56,)},
    ):
        with pytest.raises(ValueError, match="参数组合"):
            run_memcg_cost_benefit_scan(
                _u_groups(),
                _u_members,
                U_STEPS,
                high_kb=(1_000,),
                zram_limit_kb=(600,),
                **base_kwargs,
                **kw,
            )
    # 2 × 2 × 2 = 8 点 > max_points=4 → 报错
    with pytest.raises(ValueError, match="max_points"):
        run_memcg_cost_benefit_scan(
            _u_groups(),
            _u_members,
            U_STEPS,
            high_kb=(0, 1_000),
            zram_limit_kb=(600,),
            swap_in_kb_per_group_per_step=(0, 300),
            swap_in_decompress_ms_per_mb=(0.0, 5.12),
            max_points=4,
            **base_kwargs,
        )
