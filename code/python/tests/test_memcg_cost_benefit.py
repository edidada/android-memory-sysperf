"""cgroup v2 限额调参的代价-收益扫描（`memcg_cost_benefit.py`）测试（knowledge/04 第 4.4 节）。

覆盖：`MemcgConfig` 换出代价系数（`compress_ms_per_mb` / `swap_cost_some_per_mb`）校验与折算公式、
走查 R（走查 M + 5.12 / 2.56：换出 900 → 压缩 4.5 ms、some 叠加 2.25，some 峰值 60.0 → 62.25、末态 30.0 → 31.125）、
走查 N 加代价（kill 后 `relieve` 把换出代价一起打折：峰值 45.0 → 46.25、末态 16.5 → 16.75）、
走查 Q（走查 O 6 点 × `compress_ms_per_mb ∈ {0.0, 5.12}` = 12 点）`run_memcg_cost_benefit_scan` 全字段表、
`pareto / score / find` 与公共查询层报错文案、压缩比轴 4 点网格与确定性。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
    MemcgSimulator,
)
from sysperf.memcg_cost_benefit import (
    PARETO_METRICS,
    MemcgCostBenefitReport,
    MemcgCostBenefitRow,
    run_memcg_cost_benefit_scan,
)
from sysperf.memcg_whatif import flatten_memcg_summary

# ---------------------------------------------------------------------------
# 与 test_memcg.py / test_memcg_whatif.py 同口径的走查 M / N 场景
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 配置校验与折算公式
# ---------------------------------------------------------------------------


def test_memcg_config_cost_validation_and_conversion():
    cfg = MemcgConfig()
    assert (cfg.compress_ms_per_mb, cfg.swap_cost_some_per_mb) == (0.0, 0.0)
    assert cfg.compress_ms(500) == 0.0
    assert cfg.swap_cost_some(500) == 0.0

    with pytest.raises(ValueError, match="compress_ms_per_mb"):
        MemcgConfig(compress_ms_per_mb=-0.1)
    with pytest.raises(ValueError, match="compress_ms_per_mb"):
        MemcgConfig(compress_ms_per_mb=float("nan"))
    with pytest.raises(ValueError, match="swap_cost_some_per_mb"):
        MemcgConfig(swap_cost_some_per_mb=-1.0)
    with pytest.raises(ValueError, match="swap_cost_some_per_mb"):
        MemcgConfig(swap_cost_some_per_mb=float("nan"))

    cost = MemcgConfig(compress_ms_per_mb=5.12, swap_cost_some_per_mb=2.56)
    # 5.12 ms/MB = 0.005 ms/kB；2.56 点/MB = 0.0025 点/kB
    assert cost.compress_ms(500) == 2.5
    assert cost.compress_ms(300) == 1.5
    assert cost.compress_ms(100) == 0.5
    assert cost.compress_ms(0) == 0.0
    assert cost.compress_ms(-10) == 0.0
    assert cost.swap_cost_some(500) == 1.25
    assert cost.swap_cost_some(300) == 0.75
    assert cost.swap_cost_some(100) == 0.25
    assert cost.swap_cost_some(0) == 0.0
    assert cost.swap_cost_some(-1) == 0.0


# ---------------------------------------------------------------------------
# 走查 R：走查 M + 换出代价（压缩耗时 + some 反馈）
# ---------------------------------------------------------------------------


def test_walkthrough_r_cost_feedback_within_group():
    cfg = MemcgConfig(
        zram_limit_kb=1_000,
        compress_ratio=2.0,
        compress_ms_per_mb=5.12,
        swap_cost_some_per_mb=2.56,
    )
    sim = MemcgSimulator(_m_groups(), _m_members(), config=cfg, free_kb=5_000)
    results = sim.run(M_STEPS)
    bg = [r.groups[0] for r in results]
    # 步 2 / 3 / 4 分别换出 500 / 300 / 100 kB：压缩 2.5 / 1.5 / 0.5 ms，some 叠加 1.25 / 0.75 / 0.25
    assert [g.swapped_kb for g in bg] == [0, 500, 300, 100, 0]
    assert [g.compress_ms for g in bg] == [0.0, 2.5, 1.5, 0.5, 0.0]
    assert [g.swap_cost_some for g in bg] == [0.0, 1.25, 0.75, 0.25, 0.0]
    # observe(DIRECT) 之后 add_some：30→31.25、45→47.0、60→62.25；步 5 ok 衰减 31.125 / 18.0
    assert [(g.psi_some_avg10, g.psi_full_avg10) for g in bg] == [
        (15.0, 0.0),
        (31.25, 12.0),
        (47.0, 24.0),
        (62.25, 36.0),
        (31.125, 18.0),
    ]
    fg = [r.groups[1] for r in results]
    assert all(g.compress_ms == 0.0 and g.swap_cost_some == 0.0 for g in fg)
    assert [(g.psi_some_avg10, g.psi_full_avg10) for g in fg] == [(0.0, 0.0)] * 5

    summary = sim.summary()
    bg_sum = summary["groups"]["bg"]
    assert (bg_sum["compress_ms"], bg_sum["swap_cost_some"]) == (4.5, 2.25)
    assert bg_sum["swapped_kb"] == 900
    assert (bg_sum["psi_peak_some_avg10"], bg_sum["psi_peak_full_avg10"]) == (62.25, 36.0)
    assert (bg_sum["psi_some_avg10"], bg_sum["psi_full_avg10"]) == (31.125, 18.0)
    fg_sum = summary["groups"]["fg"]
    assert (fg_sum["compress_ms"], fg_sum["swap_cost_some"]) == (0.0, 0.0)
    assert (summary["free_kb"], summary["zram_used_kb"]) == (3_350, 450)

    flat = flatten_memcg_summary(summary)
    assert flat["group.bg.compress_ms"] == 4.5
    assert flat["group.bg.swap_cost_some"] == 2.25
    assert flat["group.fg.compress_ms"] == 0.0
    assert flat["group.fg.swap_cost_some"] == 0.0
    assert flat["compress_ms_total"] == 4.5
    assert flat["swap_cost_some_total"] == 2.25

    # 与零代价基线（走查 M）对比：内存账面完全不变，只是 some 被换出代价抬高
    base = MemcgSimulator(_m_groups(), _m_members(), config=_m_config(), free_kb=5_000)
    base.run(M_STEPS)
    base_summary = base.summary()
    base_bg = base_summary["groups"]["bg"]
    assert base_bg["swapped_kb"] == bg_sum["swapped_kb"] == 900
    assert (base_summary["free_kb"], base_summary["zram_used_kb"]) == (3_350, 450)
    assert base_bg["psi_peak_some_avg10"] == 60.0
    assert bg_sum["psi_peak_some_avg10"] == 62.25
    assert base_bg["psi_some_avg10"] == 30.0
    assert bg_sum["psi_some_avg10"] == 31.125
    assert base_bg["psi_peak_full_avg10"] == bg_sum["psi_peak_full_avg10"] == 36.0


# ---------------------------------------------------------------------------
# 走查 N + 代价：组内 OOM kill 后 relieve 把换出代价一起打折
# ---------------------------------------------------------------------------


def test_walkthrough_n_cost_with_oom_relieve():
    cfg = MemcgConfig(
        zram_limit_kb=400,
        compress_ratio=2.0,
        compress_ms_per_mb=5.12,
        swap_cost_some_per_mb=2.56,
    )
    sim = MemcgSimulator(_n_groups(), _n_members(), config=cfg, free_kb=4_000)
    results = sim.run(N_STEPS)
    app = [r.groups[0] for r in results]
    # 步 2 换出 400（压缩 2.0、some +1.0）；步 3 high 段换出 100（压缩 0.5、some +0.25）后 kill
    assert [g.compress_ms for g in app] == [0.0, 2.0, 0.5, 0.0, 0.0]
    assert [g.swap_cost_some for g in app] == [0.0, 1.0, 0.25, 0.0, 0.0]
    assert [(g.psi_some_avg10, g.psi_full_avg10) for g in app] == [
        (15.0, 0.0),
        (31.0, 12.0),
        (18.5, 9.6),
        (33.5, 9.6),
        (16.75, 4.8),
    ]
    assert app[2].oom_killed is not None and app[2].oom_killed.pid == 302

    summary = sim.summary()
    app_sum = summary["groups"]["app"]
    assert (app_sum["compress_ms"], app_sum["swap_cost_some"]) == (2.5, 1.25)
    assert app_sum["swapped_kb"] == 500
    # 46.25 × 0.4 = 18.5、24 × 0.4 = 9.6：kill 后的 relieve 把叠加的换出代价一并打折
    assert (app_sum["psi_peak_some_avg10"], app_sum["psi_peak_full_avg10"]) == (46.25, 24.0)
    assert (app_sum["psi_some_avg10"], app_sum["psi_full_avg10"]) == (16.75, 4.8)
    assert app_sum["killed_pids"] == [302]
    assert (summary["free_kb"], summary["zram_used_kb"]) == (3_450, 50)

    # 零代价基线（走查 N）：内存账面不变，峰值 45.0 / 24.0、末态 16.5 / 4.8
    base = MemcgSimulator(_n_groups(), _n_members(), config=_n_config(), free_kb=4_000)
    base.run(N_STEPS)
    base_app = base.summary()["groups"]["app"]
    assert (base_app["compress_ms"], base_app["swap_cost_some"]) == (0.0, 0.0)
    assert (base_app["psi_peak_some_avg10"], base_app["psi_peak_full_avg10"]) == (45.0, 24.0)
    assert (base_app["psi_some_avg10"], base_app["psi_full_avg10"]) == (16.5, 4.8)
    assert (base.summary()["free_kb"], base.summary()["zram_used_kb"]) == (3_450, 50)


# ---------------------------------------------------------------------------
# 走查 Q：走查 O 6 点 × compress_ms_per_mb ∈ {0.0, 5.12} = 12 点代价-收益账本
# ---------------------------------------------------------------------------


def _walk_q_report():
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members,
        M_STEPS,
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


# 每行：(high_kb, zram_limit_kb, compress_ms_per_mb, group_peak_usage_kb, free_floor_kb,
#        throttled_steps, high_events, reclaimed_file_kb, swapped_kb, compress_ms,
#        psi_peak_some_avg10, oom_kills, zram_peak_kb)
WALK_Q_ROWS = [
    (0, 0, 0.0, 2_400, 2_700, 0, 0, 0, 0, 0.0, 0.0, 0, 0),
    (0, 0, 5.12, 2_400, 2_700, 0, 0, 0, 0, 0.0, 0.0, 0, 0),
    (0, 1_000, 0.0, 2_400, 2_700, 0, 0, 0, 0, 0.0, 0.0, 0, 0),
    (0, 1_000, 5.12, 2_400, 2_700, 0, 0, 0, 0, 0.0, 0.0, 0, 0),
    (1_000, 0, 0.0, 2_200, 2_900, 3, 4, 200, 0, 0.0, 60.0, 0, 0),
    (1_000, 0, 5.12, 2_200, 2_900, 3, 4, 200, 0, 0.0, 60.0, 0, 0),
    (1_000, 1_000, 0.0, 1_500, 3_350, 1, 4, 200, 900, 0.0, 60.0, 0, 450),
    (1_000, 1_000, 5.12, 1_500, 3_350, 1, 4, 200, 900, 4.5, 60.0, 0, 450),
    (1_600, 0, 0.0, 2_200, 2_900, 2, 3, 200, 0, 0.0, 45.0, 0, 0),
    (1_600, 0, 5.12, 2_200, 2_900, 2, 3, 200, 0, 0.0, 45.0, 0, 0),
    (1_600, 1_000, 0.0, 2_000, 3_200, 0, 3, 200, 600, 0.0, 45.0, 0, 300),
    (1_600, 1_000, 5.12, 2_000, 3_200, 0, 3, 200, 600, 3.0, 45.0, 0, 300),
]


def test_walkthrough_q_scan_rows_and_find():
    report = _walk_q_report()
    assert isinstance(report, MemcgCostBenefitReport)
    assert len(report) == 12
    assert report.group == "bg"
    assert report.high_kb == (0, 1_000, 1_600)
    assert report.zram_limit_kb == (0, 1_000)
    assert report.compress_ms_per_mb == (0.0, 5.12)
    assert report.compress_ratio == ()
    assert report.axis_names == (
        "group.bg.high_kb",
        "memcg.zram_limit_kb",
        "memcg.compress_ms_per_mb",
    )
    assert PARETO_METRICS == (
        "group_peak_usage_kb",
        "throttled_steps",
        "compress_ms",
    )
    assert all(isinstance(row, MemcgCostBenefitRow) for row in report.rows)
    got = [
        (
            r.high_kb,
            r.zram_limit_kb,
            r.compress_ms_per_mb,
            r.group_peak_usage_kb,
            r.free_floor_kb,
            r.throttled_steps,
            r.high_events,
            r.reclaimed_file_kb,
            r.swapped_kb,
            r.compress_ms,
            r.psi_peak_some_avg10,
            r.oom_kills,
            r.zram_peak_kb,
        )
        for r in report.rows
    ]
    assert got == WALK_Q_ROWS
    # 未扫的轴取 base 配置；换出代价为 0（Q 只扫系数、不计 some）
    assert all(r.compress_ratio == 2.0 and r.swap_cost_some == 0.0 for r in report.rows)
    assert [r.total_reclaimed_kb for r in report.rows] == [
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

    # find：给齐可选轴才唯一；缺 optional 轴多匹配；取值不存在 KeyError
    row = report.find(1_000, 1_000, compress_ms_per_mb=5.12)
    assert (row.compress_ms, row.group_peak_usage_kb, row.total_reclaimed_kb) == (
        4.5,
        1_500,
        1_100,
    )
    free_row = report.find(1_000, 1_000, compress_ms_per_mb=0.0)
    assert (free_row.compress_ms, free_row.zram_peak_kb) == (0.0, 450)
    with pytest.raises(ValueError, match="请补全其余轴"):
        report.find(1_000, 1_000)
    with pytest.raises(KeyError):
        report.find(1_000, 1_000, compress_ms_per_mb=1.0)
    with pytest.raises(KeyError):
        report.find(999, 1_000, compress_ms_per_mb=0.0)

    # grid：底层的 MemcgWhatIfResult 仍可用公共查询层
    assert report.grid.marginal("memcg.compress_ms_per_mb", "compress_ms_total") == {
        0.0: 0.0,
        5.12: 1.25,
    }
    assert report.grid.pivot(
        "group.bg.high_kb", "memcg.zram_limit_kb", "group.bg.compress_ms"
    ) == {
        (0, 0): 0.0,
        (0, 1_000): 0.0,
        (1_000, 0): 0.0,
        (1_000, 1_000): 2.25,
        (1_600, 0): 0.0,
        (1_600, 1_000): 1.5,
    }
    assert report.grid.pivot_n(
        ["group.bg.high_kb"], "group.bg.compress_ms"
    ) == {
        (0,): 0.0,
        (1_000,): 1.125,
        (1_600,): 0.75,
    }


def test_walkthrough_q_pareto_and_score():
    report = _walk_q_report()

    # 默认帕累托（组峰值 / 节流步 / 压缩耗时，全部越小越好）：
    # 0.0 档的 (1 000, 1 000) 与 (1 600, 1 000) 互不支配；5.12 档同向量但压缩耗时更差被支配；无 zram 点被支配
    front = report.pareto()
    assert [(r.high_kb, r.zram_limit_kb, r.compress_ms_per_mb) for r in front] == [
        (1_000, 1_000, 0.0),
        (1_600, 1_000, 0.0),
    ]
    # 收益最大化 free_floor + 最小化峰值：free 最高（3 350）且峰值最低（1 500）的 (1 000, 1 000, 0.0) 独占
    front_free = report.pareto(
        ("free_floor_kb", "group_peak_usage_kb"), maximize=("free_floor_kb",)
    )
    assert [(r.high_kb, r.zram_limit_kb, r.compress_ms_per_mb) for r in front_free] == [
        (1_000, 1_000, 0.0)
    ]
    # 体验（some 峰值越低越好）× 收益（free 越高越好）：不限 / high=1 000 / high=1 600 三档权衡
    front_some = report.pareto(
        ("psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",)
    )
    assert [(r.high_kb, r.zram_limit_kb, r.compress_ms_per_mb) for r in front_some] == [
        (0, 0, 0.0),
        (1_000, 1_000, 0.0),
        (1_600, 1_000, 0.0),
    ]
    # 回收总量 + 压缩耗时：不设 high（0, 0, 0.0）独占（回收 0、压缩 0）
    front_reclaim = report.pareto(("total_reclaimed_kb", "compress_ms"))
    assert [(r.high_kb, r.zram_limit_kb, r.compress_ms_per_mb) for r in front_reclaim] == [
        (0, 0, 0.0)
    ]

    # score：组峰值 + 节流步数（越小越好），span 峰值 = 900、span 节流 = 3
    ranked = report.score({"group_peak_usage_kb": 1.0, "throttled_steps": 1.0})
    assert [score for _, score in ranked] == [
        0.333333,
        0.333333,
        0.555556,
        0.555556,
        1.0,
        1.0,
        1.0,
        1.0,
        1.444444,
        1.444444,
        1.777778,
        1.777778,
    ]
    assert [(r.high_kb, r.zram_limit_kb, r.compress_ms_per_mb) for r, _ in ranked] == [
        (1_000, 1_000, 0.0),
        (1_000, 1_000, 5.12),
        (1_600, 1_000, 0.0),
        (1_600, 1_000, 5.12),
        (0, 0, 0.0),
        (0, 0, 5.12),
        (0, 1_000, 0.0),
        (0, 1_000, 5.12),
        (1_600, 0, 0.0),
        (1_600, 0, 5.12),
        (1_000, 0, 0.0),
        (1_000, 0, 5.12),
    ]
    # score maximize：free_floor 越高越好，span = 3 350 − 2 700 = 650
    ranked_free = report.score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))
    assert [score for _, score in ranked_free] == [
        0.0,
        0.0,
        0.230769,
        0.230769,
        0.692308,
        0.692308,
        0.692308,
        0.692308,
        1.0,
        1.0,
        1.0,
        1.0,
    ]
    assert (ranked_free[0][0].high_kb, ranked_free[0][0].zram_limit_kb) == (1_000, 1_000)
    assert (
        ranked_free[-1][0].high_kb,
        ranked_free[-1][0].zram_limit_kb,
        ranked_free[-1][0].compress_ms_per_mb,
    ) == (0, 1_000, 5.12)

    # 校验与报错文案（来自公共查询层 whatif_query）
    with pytest.raises(ValueError, match="metrics 不能为空"):
        report.pareto(())
    with pytest.raises(ValueError, match="maximize"):
        report.pareto(("free_floor_kb",), maximize=("throttled_steps",))
    with pytest.raises(ValueError, match="未知的 MemcgCostBenefitRow 指标"):
        report.pareto(("nope",))
    with pytest.raises(ValueError, match="weights 不能为空"):
        report.score({})
    with pytest.raises(ValueError, match="不能为负"):
        report.score({"free_floor_kb": -1.0})
    with pytest.raises(ValueError, match="不是数值"):
        report.score({"free_floor_kb": "x"})
    with pytest.raises(ValueError, match="未知的 MemcgCostBenefitRow 指标"):
        report.score({"nope": 1.0})


# ---------------------------------------------------------------------------
# 扫描参数校验
# ---------------------------------------------------------------------------


def test_scan_validation():
    with pytest.raises(ValueError, match="未知的组"):
        run_memcg_cost_benefit_scan(
            _m_groups(), _m_members, M_STEPS, group="nope", config=_m_config(), free_kb=5_000
        )
    with pytest.raises(ValueError, match="high_kb 不能为空"):
        run_memcg_cost_benefit_scan(
            _m_groups(), _m_members, M_STEPS, group="bg", high_kb=(), config=_m_config(), free_kb=5_000
        )
    with pytest.raises(ValueError, match="zram_limit_kb 不能为空"):
        run_memcg_cost_benefit_scan(
            _m_groups(),
            _m_members,
            M_STEPS,
            group="bg",
            zram_limit_kb=(),
            config=_m_config(),
            free_kb=5_000,
        )
    with pytest.raises(ValueError, match="compress_ms_per_mb 不能为空"):
        run_memcg_cost_benefit_scan(
            _m_groups(),
            _m_members,
            M_STEPS,
            group="bg",
            compress_ms_per_mb=(),
            config=_m_config(),
            free_kb=5_000,
        )
    with pytest.raises(ValueError, match="compress_ratio 不能为空"):
        run_memcg_cost_benefit_scan(
            _m_groups(),
            _m_members,
            M_STEPS,
            group="bg",
            compress_ratio=(),
            config=_m_config(),
            free_kb=5_000,
        )
    with pytest.raises(ValueError, match="参数组合"):
        run_memcg_cost_benefit_scan(
            _m_groups(), _m_members, M_STEPS, group="bg", high_kb=(-1,), config=_m_config(), free_kb=5_000
        )
    with pytest.raises(ValueError, match="compress_ms_per_mb"):
        run_memcg_cost_benefit_scan(
            _m_groups(),
            _m_members,
            M_STEPS,
            group="bg",
            high_kb=(1_000,),
            zram_limit_kb=(1_000,),
            compress_ms_per_mb=(-1.0,),
            config=_m_config(),
            free_kb=5_000,
        )
    with pytest.raises(ValueError, match="max_points"):
        run_memcg_cost_benefit_scan(
            _m_groups(), _m_members, M_STEPS, group="bg", config=_m_config(), free_kb=5_000, max_points=1
        )


# ---------------------------------------------------------------------------
# 压缩比轴：high_kb ∈ {1 000, 1 600} × compress_ratio ∈ {2.0, 4.0}（zram 上限 1 000）
# ---------------------------------------------------------------------------


def test_scan_with_compress_ratio_axis_and_determinism():
    def _scan():
        return run_memcg_cost_benefit_scan(
            _m_groups(),
            _m_members,
            M_STEPS,
            group="bg",
            high_kb=(1_000, 1_600),
            zram_limit_kb=(1_000,),
            compress_ratio=(2.0, 4.0),
            config=_m_config(),
            free_kb=5_000,
        )

    report = _scan()
    assert len(report) == 4
    assert report.axis_names == (
        "group.bg.high_kb",
        "memcg.zram_limit_kb",
        "memcg.compress_ratio",
    )
    assert report.compress_ms_per_mb == () and report.compress_ratio == (2.0, 4.0)
    got = [
        (
            r.high_kb,
            r.compress_ratio,
            r.group_peak_usage_kb,
            r.free_floor_kb,
            r.throttled_steps,
            r.reclaimed_file_kb,
            r.swapped_kb,
            r.zram_peak_kb,
            r.compress_ms,
            r.compress_ms_per_mb,
            r.psi_peak_some_avg10,
        )
        for r in report.rows
    ]
    # ratio 4.0：同样的换出量占更少 zram（900→225、600→150），宿主 free 底 +225 / +150；压缩代价系数未开仍 0
    assert got == [
        (1_000, 2.0, 1_500, 3_350, 1, 200, 900, 450, 0.0, 0.0, 60.0),
        (1_000, 4.0, 1_500, 3_575, 1, 200, 900, 225, 0.0, 0.0, 60.0),
        (1_600, 2.0, 2_000, 3_200, 0, 200, 600, 300, 0.0, 0.0, 45.0),
        (1_600, 4.0, 2_000, 3_350, 0, 200, 600, 150, 0.0, 0.0, 45.0),
    ]
    assert report.grid.pivot(
        "group.bg.high_kb", "memcg.compress_ratio", "free_floor_kb"
    ) == {
        (1_000, 2.0): 3_350.0,
        (1_000, 4.0): 3_575.0,
        (1_600, 2.0): 3_200.0,
        (1_600, 4.0): 3_350.0,
    }
    assert report.grid.marginal("memcg.compress_ratio", "group.bg.swapped_kb") == {
        2.0: 750.0,
        4.0: 750.0,
    }
    # find：只给必备轴 + compress_ratio
    with pytest.raises(ValueError, match="请补全其余轴"):
        report.find(1_000, 1_000)
    row = report.find(1_000, 1_000, compress_ratio=4.0)
    assert (row.zram_peak_kb, row.free_floor_kb, row.compress_ms_per_mb) == (
        225,
        3_575,
        0.0,
    )
    # 确定性：同参数扫两遍逐行相同
    again = _scan()
    assert again.rows == report.rows
    assert again.grid.points == report.grid.points
