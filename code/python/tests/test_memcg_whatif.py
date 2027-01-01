"""cgroup v2 限额调参 what-if 扫描（`memcg_whatif.py`）测试（knowledge/04 第 4.3 节）。

覆盖：轴名解析与规范写法（`memcg.*` / `group.<组名>.*`）、`apply_axes` 替换与校验、`flatten_memcg_summary`、
`run_memcg_grid` 约束校验与非法组合包装、走查 O（`group.bg.high_kb × memcg.zram_limit_kb` 6 点全字段手算：
无限额基线 / 只 high 节流 / high + zram 换出）、走查 P（`group.app.max_kb × memcg.compress_ratio` 6 点：
只节流 / 组内 OOM kill / max 留到 1 600 退化回只节流 / 压缩比 4.0 少占 zram）、
`find / values / best / marginal / pivot / pivot3 / pareto / score / rows`、确定性。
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
from sysperf.memcg_whatif import (
    DERIVED_METRICS,
    GROUP_FIELDS,
    MEMCG_CONFIG_FIELDS,
    apply_axes,
    canonical_axis_name,
    flatten_memcg_summary,
    metric_value,
    parse_axis,
    run_memcg_grid,
)


# ---------------------------------------------------------------------------
# 公共场景：走查 M（bg high=1 000 节流；无限额基线）与走查 N（app max 触顶 OOM）——与 test_memcg.py 同口径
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


def _walk_o_grid(max_points=256):
    """走查 O：`group.bg.high_kb ∈ {0, 1 000, 1 600}` × `memcg.zram_limit_kb ∈ {0, 1 000}`（6 点）。"""
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
        max_points=max_points,
    )


def _walk_p_grid():
    """走查 P：`group.app.max_kb ∈ {0, 1 300, 1 600}` × `memcg.compress_ratio ∈ {2.0, 4.0}`（6 点）。"""
    return run_memcg_grid(
        _n_groups(),
        _n_members,
        N_STEPS,
        {"group.app.max_kb": [0, 1_300, 1_600], "memcg.compress_ratio": [2.0, 4.0]},
        config=_n_config(),
        free_kb=4_000,
    )


# ---------------------------------------------------------------------------
# 轴名解析 / apply_axes / 扁平化
# ---------------------------------------------------------------------------


def test_parse_axis_and_fields():
    assert MEMCG_CONFIG_FIELDS == {
        "zram_limit_kb",
        "compress_ratio",
        "kill_adj",
        "compress_ms_per_mb",
        "swap_cost_some_per_mb",
        "swap_in_kb_per_group_per_step",
        "swap_in_decompress_ms_per_mb",
        "swap_in_cost_some_per_mb",
    }
    assert GROUP_FIELDS == {"high_kb", "max_kb", "oom_group", "low_kb", "compressibility"}
    assert DERIVED_METRICS == ("first_oom_kill_step", "oom_kill_steps")

    assert parse_axis("memcg.zram_limit_kb") == ("memcg", "", "zram_limit_kb")
    assert parse_axis("memcg.compress_ratio") == ("memcg", "", "compress_ratio")
    assert parse_axis("memcg.kill_adj") == ("memcg", "", "kill_adj")
    assert parse_axis("memcg.compress_ms_per_mb") == ("memcg", "", "compress_ms_per_mb")
    assert parse_axis("memcg.swap_cost_some_per_mb") == (
        "memcg",
        "",
        "swap_cost_some_per_mb",
    )
    assert parse_axis("memcg.swap_in_kb_per_group_per_step") == (
        "memcg",
        "",
        "swap_in_kb_per_group_per_step",
    )
    assert parse_axis("memcg.swap_in_decompress_ms_per_mb") == (
        "memcg",
        "",
        "swap_in_decompress_ms_per_mb",
    )
    assert parse_axis("memcg.swap_in_cost_some_per_mb") == (
        "memcg",
        "",
        "swap_in_cost_some_per_mb",
    )
    assert parse_axis("group.bg.high_kb") == ("group", "bg", "high_kb")
    assert parse_axis("group.app_0.max_kb") == ("group", "app_0", "max_kb")
    assert parse_axis("group.app.oom_group") == ("group", "app", "oom_group")

    assert canonical_axis_name("memcg.kill_adj") == "memcg.kill_adj"
    assert canonical_axis_name("group.bg.max_kb") == "group.bg.max_kb"

    # psi 嵌套配置、bool 字段 kill_heaviest 都不是轴
    for bad in ("memcg.psi", "memcg.kill_heaviest", "memcg.usage_kb"):
        with pytest.raises(ValueError, match="MemcgConfig"):
            parse_axis(bad)
    for bad in ("group.bg", "group.bg.usage_kb", "group..high_kb", "group.bg.name"):
        with pytest.raises(ValueError, match="MemcgGroupConfig"):
            parse_axis(bad)
    with pytest.raises(ValueError, match="无法识别"):
        parse_axis("bg.high_kb")
    with pytest.raises(ValueError, match="非空字符串"):
        parse_axis("")


def test_apply_axes_replaces_without_mutating_base():
    groups = [MemcgGroupConfig("bg", high_kb=1_000), MemcgGroupConfig("fg")]
    config = MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)
    new_groups, new_config = apply_axes(
        groups,
        config,
        {
            "group.bg.high_kb": 1_600,
            "memcg.zram_limit_kb": 0,
            "memcg.compress_ratio": 4.0,
            "memcg.kill_adj": 500,
        },
    )
    assert [(g.name, g.high_kb, g.max_kb) for g in new_groups] == [
        ("bg", 1_600, 0),
        ("fg", 0, 0),
    ]
    assert new_groups[1] is groups[1]  # 未改动的组原样复用
    assert (new_config.zram_limit_kb, new_config.compress_ratio, new_config.kill_adj) == (
        0,
        4.0,
        500,
    )
    # 基准对象（frozen）不被修改
    assert (groups[0].high_kb, config.zram_limit_kb, config.compress_ratio) == (
        1_000,
        1_000,
        2.0,
    )

    # 只替换 max_kb
    g2, c2 = apply_axes(groups, config, {"group.fg.max_kb": 900})
    assert [(g.name, g.high_kb, g.max_kb) for g in g2] == [("bg", 1_000, 0), ("fg", 0, 900)]
    assert c2 is config

    with pytest.raises(ValueError, match="未知的组"):
        apply_axes(groups, config, {"group.nope.high_kb": 1})
    with pytest.raises(ValueError, match="high_kb"):
        apply_axes(groups, config, {"group.bg.high_kb": -1})
    with pytest.raises(ValueError, match="max_kb"):
        apply_axes(groups, config, {"group.fg.max_kb": -1})
    with pytest.raises(ValueError, match="zram_limit_kb"):
        apply_axes(groups, config, {"memcg.zram_limit_kb": -1})
    with pytest.raises(ValueError, match="compress_ratio"):
        apply_axes(groups, config, {"memcg.compress_ratio": 1.0})
    with pytest.raises(ValueError, match="compress_ratio"):
        apply_axes(groups, config, {"memcg.compress_ratio": float("nan")})
    with pytest.raises(ValueError, match="kill_adj"):
        apply_axes(groups, config, {"memcg.kill_adj": 1_001})


def test_flatten_memcg_summary_of_walkthrough_m():
    sim = MemcgSimulator(_m_groups(), _m_members(), config=_m_config(), free_kb=5_000)
    sim.run(M_STEPS)
    flat = flatten_memcg_summary(sim.summary())
    assert flat["steps"] == 5
    assert flat["free_kb"] == 3_350
    assert flat["zram_used_kb"] == 450
    assert flat["zram_peak_kb"] == 450
    assert flat["group.bg.peak_usage_kb"] == 1_500
    assert flat["group.bg.high_events"] == 4
    assert flat["group.bg.throttled_steps"] == 1
    assert flat["group.bg.reclaimed_file_kb"] == 200
    assert flat["group.bg.swapped_kb"] == 900
    assert flat["group.bg.psi_peak_some_avg10"] == 60.0
    assert flat["group.bg.psi_peak_full_avg10"] == 36.0
    assert flat["group.bg.killed_pids"] == []
    assert flat["group.fg.usage_kb"] == 1_300
    assert flat["group.fg.psi_peak_some_avg10"] == 0.0
    assert flat["oom_kills_total"] == 0
    assert flat["throttled_steps_total"] == 1
    assert flat["reclaimed_file_kb_total"] == 200
    assert flat["swapped_kb_total"] == 900
    # 换入未开启：换入字段恒 0，跨组总额为 0
    assert flat["group.bg.swap_in_kb"] == 0
    assert flat["group.bg.swap_in_ms"] == 0.0
    assert flat["group.bg.swap_in_cost_some"] == 0.0
    assert flat["swap_in_kb_total"] == 0
    assert flat["swap_in_ms_total"] == 0.0
    assert flat["swap_in_cost_some_total"] == 0.0


# ---------------------------------------------------------------------------
# run_memcg_grid 约束校验 / 非法组合包装
# ---------------------------------------------------------------------------


def test_run_memcg_grid_validation():
    with pytest.raises(ValueError, match="axes 不能为空"):
        run_memcg_grid(_m_groups(), _m_members, M_STEPS, {}, config=_m_config(), free_kb=5_000)
    with pytest.raises(ValueError, match="取值不能为空"):
        run_memcg_grid(
            _m_groups(),
            _m_members,
            M_STEPS,
            {"group.bg.high_kb": []},
            config=_m_config(),
            free_kb=5_000,
        )
    with pytest.raises(ValueError, match="无法识别"):
        run_memcg_grid(
            _m_groups(),
            _m_members,
            M_STEPS,
            {"foo": [1]},
            config=_m_config(),
            free_kb=5_000,
        )
    with pytest.raises(ValueError, match="未知的组"):
        run_memcg_grid(
            _m_groups(),
            _m_members,
            M_STEPS,
            {"group.nope.high_kb": [0]},
            config=_m_config(),
            free_kb=5_000,
        )
    with pytest.raises(ValueError, match="max_points"):
        _walk_o_grid(max_points=0)
    with pytest.raises(ValueError, match="超过 max_points"):
        _walk_o_grid(max_points=4)  # 6 点网格 > 4

    # 某个组合非法：包装成「参数组合 {...} 非法: ...」，保留原始 ValueError 为 __cause__
    with pytest.raises(ValueError, match="参数组合") as exc_info:
        run_memcg_grid(
            _m_groups(),
            _m_members,
            M_STEPS,
            {"group.bg.high_kb": [1_000, -5]},
            config=_m_config(),
            free_kb=5_000,
        )
    msg = str(exc_info.value)
    assert "非法" in msg and "high_kb" in msg
    assert isinstance(exc_info.value.__cause__, ValueError)

    with pytest.raises(ValueError, match="非法") as exc_info:
        run_memcg_grid(
            _m_groups(),
            _m_members,
            M_STEPS,
            {"memcg.compress_ratio": [1.0]},
            config=_m_config(),
            free_kb=5_000,
        )
    assert "compress_ratio 必须 > 1" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, ValueError)

    # members_factory 每点调用一次：返回的成员对象不能被跨点复用（用计数确认调用次数 = 点数）
    calls = []

    def factory():
        calls.append(1)
        return _m_members()

    run_memcg_grid(
        _m_groups(),
        factory,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600]},
        config=_m_config(),
        free_kb=5_000,
    )
    assert len(calls) == 3


# ---------------------------------------------------------------------------
# 走查 O：memory.high × 共享 zram 上限（6 点全字段手算）
# ---------------------------------------------------------------------------


# 每点：(high_kb, zram_limit_kb, bg_peak_usage, bg_high_events, bg_throttled, bg_file, bg_swapped,
#        bg_psi_some, bg_psi_full, bg_psi_peak_some, bg_psi_peak_full, free_kb, zram_used, zram_peak,
#        free_floor)
WALK_O = [
    (0, 0, 2_400, 0, 0, 0, 0, 0.0, 0.0, 0.0, 0.0, 2_700, 0, 0, 2_700),
    (0, 1_000, 2_400, 0, 0, 0, 0, 0.0, 0.0, 0.0, 0.0, 2_700, 0, 0,2_700),
    (1_000, 0, 2_200, 4, 3, 200, 0, 30.0, 18.0, 60.0, 36.0, 2_900, 0, 0, 2_900),
    (1_000, 1_000, 1_500, 4, 1, 200, 900, 30.0, 18.0, 60.0, 36.0, 3_350, 450, 450, 3_350),
    (1_600, 0, 2_200, 3, 2, 200, 0, 22.5, 12.0, 45.0, 24.0, 2_900, 0, 0, 2_900),
    (1_600, 1_000, 2_000, 3, 0, 200, 600, 22.5, 12.0, 45.0, 24.0, 3_200, 300, 300, 3_200),
]


def test_walkthrough_o_grid_all_fields():
    result = _walk_o_grid()
    assert result.axis_names == ("group.bg.high_kb", "memcg.zram_limit_kb")
    assert result.axis_values == {
        "group.bg.high_kb": (0, 1_000, 1_600),
        "memcg.zram_limit_kb": (0, 1_000),
    }
    assert len(result) == 6
    for point, row in zip(result.points, WALK_O):
        (
            high,
            zram_limit,
            peak,
            high_events,
            throttled,
            file_kb,
            swapped,
            psi_some,
            psi_full,
            psi_peak_some,
            psi_peak_full,
            free_kb,
            zram_used,
            zram_peak,
            free_floor,
        ) = row
        assert point.params == {"group.bg.high_kb": high, "memcg.zram_limit_kb": zram_limit}
        s = point.summary
        assert s["steps"] == 5
        assert s["group.bg.peak_usage_kb"] == peak
        assert s["group.bg.high_events"] == high_events
        assert s["group.bg.max_events"] == 0
        assert s["group.bg.oom_events"] == 0
        assert s["group.bg.oom_kills"] == 0
        assert s["group.bg.throttled_steps"] == throttled
        assert s["group.bg.reclaimed_file_kb"] == file_kb
        assert s["group.bg.swapped_kb"] == swapped
        assert s["group.bg.psi_some_avg10"] == psi_some
        assert s["group.bg.psi_full_avg10"] == psi_full
        assert s["group.bg.psi_peak_some_avg10"] == psi_peak_some
        assert s["group.bg.psi_peak_full_avg10"] == psi_peak_full
        assert s["group.bg.killed_pids"] == []
        # fg 组在所有点都不受限：usage 1 300、PSI 恒 0
        assert s["group.fg.usage_kb"] == 1_300
        assert s["group.fg.peak_usage_kb"] == 1_300
        assert s["group.fg.throttled_steps"] == 0
        assert s["group.fg.psi_peak_some_avg10"] == 0.0
        assert s["free_kb"] == free_kb
        assert s["zram_used_kb"] == zram_used
        assert s["zram_peak_kb"] == zram_peak
        assert s["free_floor_kb"] == free_floor
        assert s["oom_kills_total"] == 0
        assert s["throttled_steps_total"] == throttled
        assert s["swapped_kb_total"] == swapped
        assert s["reclaimed_file_kb_total"] == file_kb
        assert point.kill_steps == ()
        assert point.first_oom_kill_step is None
        assert metric_value(point, "oom_kill_steps") == 0

    # 末尾 usage：high=0 时 bg 2 400；high=1 000 时 1 000 + 300（步 4 追加 400 后节流）… 以表为准直接取 summary
    assert result.values("group.bg.usage_kb") == [2_400, 2_400, 2_200, 1_300, 2_200, 1_600]
    assert result.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]


def test_walkthrough_o_queries_marginal_pivot_pivot3():
    result = _walk_o_grid()
    # find：完整键唯一
    p = result.find({"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 1_000})
    assert p.summary["group.bg.peak_usage_kb"] == 1_500
    assert p.summary["free_kb"] == 3_350
    # 部分键唯一（zram_limit 只有一个轴值匹配时）
    p0 = result.find({"group.bg.high_kb": 0, "memcg.zram_limit_kb": 0})
    assert p0.summary["free_kb"] == 2_700
    with pytest.raises(ValueError, match="匹配到 2 个点"):
        result.find({"group.bg.high_kb": 1_000})
    with pytest.raises(KeyError):
        result.find({"group.bg.high_kb": 999, "memcg.zram_limit_kb": 0})
    with pytest.raises(ValueError, match="未知轴"):
        result.find({"memcg.kill_adj": 900})

    # best
    assert result.best("group.bg.peak_usage_kb").params == {
        "group.bg.high_kb": 1_000,
        "memcg.zram_limit_kb": 1_000,
    }
    assert result.best("free_kb", minimize=False).params == {
        "group.bg.high_kb": 1_000,
        "memcg.zram_limit_kb": 1_000,
    }
    assert result.best("group.bg.throttled_steps").params == {
        "group.bg.high_kb": 0,
        "memcg.zram_limit_kb": 0,
    }
    with pytest.raises(ValueError, match="None"):
        result.best("first_oom_kill_step")

    # marginal：high 轴对 free_kb 的均值（每档 2 点，精确）
    assert result.marginal("group.bg.high_kb", "free_kb") == {
        0: 2_700.0,
        1_000: 3_125.0,
        1_600: 3_050.0,
    }
    # zram 轴对节流步数的均值（每档 3 点）：zram=0 → (0+3+2)/3；zram=1 000 → (0+1+0)/3
    marg = result.marginal("memcg.zram_limit_kb", "group.bg.throttled_steps")
    assert marg[0] == pytest.approx(5.0 / 3.0)
    assert marg[1_000] == pytest.approx(1.0 / 3.0)
    with pytest.raises(ValueError, match="未知轴"):
        result.marginal("memcg.kill_adj", "free_kb")

    # pivot：两轴交叉表（2 轴网格每格只有 1 点）
    assert result.pivot("group.bg.high_kb", "memcg.zram_limit_kb", "group.bg.peak_usage_kb") == {
        (0, 0): 2_400.0,
        (0, 1_000): 2_400.0,
        (1_000, 0): 2_200.0,
        (1_000, 1_000): 1_500.0,
        (1_600, 0): 2_200.0,
        (1_600, 1_000): 2_000.0,
    }
    with pytest.raises(ValueError, match="两个不同的轴"):
        result.pivot("group.bg.high_kb", "group.bg.high_kb", "free_kb")

    # pivot3：3 轴网格（fg.max_kb 固定 0 不改结果），其余轴取均值
    grid3 = run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {
            "group.bg.high_kb": [1_000, 1_600],
            "memcg.zram_limit_kb": [0, 1_000],
            "group.fg.max_kb": [0],
        },
        config=_m_config(),
        free_kb=5_000,
    )
    assert len(grid3) == 4
    assert grid3.pivot3(
        "group.bg.high_kb", "memcg.zram_limit_kb", "group.fg.max_kb", "free_kb"
    ) == {
        (1_000, 0, 0): 2_900.0,
        (1_000, 1_000, 0): 3_350.0,
        (1_600, 0, 0): 2_900.0,
        (1_600, 1_000, 0): 3_200.0,
    }
    with pytest.raises(ValueError, match="三个不同的轴"):
        grid3.pivot3(
            "group.bg.high_kb", "group.bg.high_kb", "group.fg.max_kb", "free_kb"
        )

    # rows
    rows = result.rows(["free_kb", "group.bg.throttled_steps"])
    assert rows[0] == {
        "group.bg.high_kb": 0,
        "memcg.zram_limit_kb": 0,
        "free_kb": 2_700,
        "group.bg.throttled_steps": 0,
    }
    assert rows[3]["free_kb"] == 3_350 and rows[3]["group.bg.throttled_steps"] == 1

    # metric_value：未知指标
    with pytest.raises(ValueError, match="未知指标"):
        metric_value(result.points[0], "nope")


def test_walkthrough_o_pareto_and_score():
    result = _walk_o_grid()
    # 默认帕累托：peak_usage / throttled / zram_peak 均越小越好
    # p1 (2400, 0, 0)、p4 (1500, 1, 450)、p5 (2200, 2, 0)、p6 (2000, 0, 300) 入选；
    # p2 与 p1 向量相同（只留先出现的 p1）；p3 (2200, 3, 0) 被 p5 支配
    front = result.pareto(
        ("group.bg.peak_usage_kb", "group.bg.throttled_steps", "zram_peak_kb")
    )
    assert [p.params for p in front] == [
        {"group.bg.high_kb": 0, "memcg.zram_limit_kb": 0},
        {"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 1_000},
        {"group.bg.high_kb": 1_600, "memcg.zram_limit_kb": 0},
        {"group.bg.high_kb": 1_600, "memcg.zram_limit_kb": 1_000},
    ]
    # 单指标 → 只留 peak_usage 最小的 p4
    assert [p.params for p in result.pareto(("group.bg.peak_usage_kb",))] == [
        {"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 1_000}
    ]
    # maximize：节流步数越小越好、宿主 free 越大越好 → p4 (1, 3350) 与 p6 (0, 3200)
    front_max = result.pareto(
        ("group.bg.throttled_steps", "free_kb"), maximize=("free_kb",)
    )
    assert [p.params for p in front_max] == [
        {"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 1_000},
        {"group.bg.high_kb": 1_600, "memcg.zram_limit_kb": 1_000},
    ]
    with pytest.raises(ValueError, match="metrics 不能为空"):
        result.pareto(())
    with pytest.raises(ValueError, match="maximize"):
        result.pareto(("free_kb",), maximize=("group.bg.peak_usage_kb",))

    # score：peak_usage（越小越好）+ throttled_steps（越小越好）
    # span peak = 2400-1500 = 900，span throttle = 3
    # p4=0+1/3=0.333333, p6=500/900=0.555556, p1=p2=1.0, p5=700/900+2/3=1.444444, p3=700/900+1=1.777778
    ranked = result.score({"group.bg.peak_usage_kb": 1.0, "group.bg.throttled_steps": 1.0})
    assert [score for _, score in ranked] == [
        0.333333,
        0.555556,
        1.0,
        1.0,
        1.444444,
        1.777778,
    ]
    assert [p.params for p, _ in ranked] == [
        {"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 1_000},
        {"group.bg.high_kb": 1_600, "memcg.zram_limit_kb": 1_000},
        {"group.bg.high_kb": 0, "memcg.zram_limit_kb": 0},
        {"group.bg.high_kb": 0, "memcg.zram_limit_kb": 1_000},
        {"group.bg.high_kb": 1_600, "memcg.zram_limit_kb": 0},
        {"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 0},
    ]
    # maximize：free_kb 越大越好 — span = 3350-2700 = 650
    ranked_free = result.score({"free_kb": 1.0}, maximize=("free_kb",))
    assert [score for _, score in ranked_free] == [
        0.0,
        0.230769,
        0.692308,
        0.692308,
        1.0,
        1.0,
    ]
    assert ranked_free[0][0].params == {
        "group.bg.high_kb": 1_000,
        "memcg.zram_limit_kb": 1_000,
    }
    # score / pareto 的校验
    with pytest.raises(ValueError, match="weights 不能为空"):
        result.score({})
    with pytest.raises(ValueError, match="不能为负"):
        result.score({"free_kb": -1.0})
    with pytest.raises(ValueError, match="不是数值"):
        result.score({"free_kb": True})
    with pytest.raises(ValueError, match="maximize"):
        result.score({"free_kb": 1.0}, maximize=("group.bg.peak_usage_kb",))
    with pytest.raises(ValueError, match="未知指标"):
        result.score({"nope": 1.0})
    with pytest.raises(ValueError, match="不是数值"):
        result.score({"group.bg.killed_pids": 1.0})
    with pytest.raises(ValueError, match="None"):
        result.score({"first_oom_kill_step": 1.0})


# ---------------------------------------------------------------------------
# 走查 P：memory.max × compress_ratio（只节流 / 组内 OOM kill / 压缩比 4.0 少占 zram）
# ---------------------------------------------------------------------------


# 每点：(max_kb, compress_ratio, free_kb, zram_used, zram_peak, oom_kills, kill_steps, psi_some,
#        psi_full, psi_peak_some, psi_peak_full, free_floor)
WALK_P = [
    (0, 2.0, 3_250, 250, 250, 0, (), 30.0, 18.0, 60.0, 36.0, 3_250),
    (0, 4.0, 3_375, 125, 125, 0, (), 30.0, 18.0, 60.0, 36.0, 3_375),
    (1_300, 2.0, 3_450, 50, 250, 1, (3,), 16.5, 4.8, 45.0, 24.0, 3_450),
    (1_300, 4.0, 3_475, 25, 125, 1, (3,), 16.5, 4.8, 45.0, 24.0, 3_475),
    (1_600, 2.0, 3_250, 250, 250, 0, (), 30.0, 18.0, 60.0, 36.0, 3_250),
    (1_600, 4.0, 3_375, 125, 125, 0, (), 30.0, 18.0, 60.0, 36.0, 3_375),
]


def test_walkthrough_p_max_and_compress_ratio_grid():
    result = _walk_p_grid()
    assert result.axis_names == ("group.app.max_kb", "memcg.compress_ratio")
    assert len(result) == 6
    for point, row in zip(result.points, WALK_P):
        (
            max_kb,
            ratio,
            free_kb,
            zram_used,
            zram_peak,
            oom_kills,
            kill_steps,
            psi_some,
            psi_full,
            psi_peak_some,
            psi_peak_full,
            free_floor,
        ) = row
        assert point.params == {"group.app.max_kb": max_kb, "memcg.compress_ratio": ratio}
        s = point.summary
        # 所有点的 high 段行为一致：high_events=4、file 400、swapped 500、throttled 2、末尾 usage 1 500
        assert s["group.app.high_events"] == 4
        assert s["group.app.usage_kb"] == 1_500
        assert s["group.app.peak_usage_kb"] == 1_500
        assert s["group.app.throttled_steps"] == 2
        assert s["group.app.reclaimed_file_kb"] == 400
        assert s["group.app.swapped_kb"] == 500
        assert s["group.app.psi_some_avg10"] == psi_some
        assert s["group.app.psi_full_avg10"] == psi_full
        assert s["group.app.psi_peak_some_avg10"] == psi_peak_some
        assert s["group.app.psi_peak_full_avg10"] == psi_peak_full
        assert s["group.app.oom_kills"] == oom_kills
        assert s["oom_kills_total"] == oom_kills
        assert s["free_kb"] == free_kb
        assert s["zram_used_kb"] == zram_used
        assert s["zram_peak_kb"] == zram_peak
        assert s["free_floor_kb"] == free_floor
        assert point.kill_steps == kill_steps
        assert point.first_oom_kill_step == (kill_steps[0] if kill_steps else None)
        assert metric_value(point, "oom_kill_steps") == len(kill_steps)

    # max=1 300 时组内 OOM 杀掉 app_cache（唯一 adj >= 900），释放量 = zram 压缩块（2.0 → 200；4.0 → 100）
    p2 = result.find({"group.app.max_kb": 1_300, "memcg.compress_ratio": 2.0})
    assert p2.summary["group.app.max_events"] == 2
    assert p2.summary["group.app.oom_events"] == 2
    assert p2.summary["group.app.killed_pids"] == [302]
    p3 = result.find({"group.app.max_kb": 1_300, "memcg.compress_ratio": 4.0})
    assert p3.summary["group.app.max_events"] == 2
    assert p3.summary["group.app.oom_events"] == 2
    assert p3.summary["group.app.killed_pids"] == [302]
    assert p3.summary["free_kb"] - p2.summary["free_kb"] == 25  # 少占的 zram 压缩块（25 对 50）
    # max=1 600 高于 high 段稳不住的 1 500 → 与不设 max 完全等价（只节流、不 OOM）
    for ratio in (2.0, 4.0):
        a = result.find({"group.app.max_kb": 0, "memcg.compress_ratio": ratio})
        b = result.find({"group.app.max_kb": 1_600, "memcg.compress_ratio": ratio})
        assert a.summary == b.summary
        assert a.kill_steps == b.kill_steps == ()

    # 压缩比 4.0 对 free_kb 的主效应：max=0/1 600 两点各多 125（少占的 zram 压缩块），max=1 300 只多 25
    # （被杀 app_cache 的 zram 压缩块也从 200 降到 100，释放量变小）→ 均值 +275/3
    marg = result.marginal("memcg.compress_ratio", "free_kb")
    assert marg[2.0] == pytest.approx((3_250 + 3_450 + 3_250) / 3)
    assert marg[4.0] == pytest.approx((3_375 + 3_475 + 3_375) / 3)
    assert marg[4.0] - marg[2.0] == pytest.approx(275.0 / 3.0)

    # best：oom_kills 最小 → 第一个无 kill 的点 (max=0, ratio=2.0)
    assert result.best("oom_kills_total").params == {
        "group.app.max_kb": 0,
        "memcg.compress_ratio": 2.0,
    }
    # 帕累托：oom_kills 与 free_kb 都越小越好的反例——用 maximize free_kb 同时 minimize oom_kills
    front = result.pareto(("oom_kills_total", "free_kb"), maximize=("free_kb",))
    assert [p.params for p in front] == [
        {"group.app.max_kb": 0, "memcg.compress_ratio": 4.0},
        {"group.app.max_kb": 1_300, "memcg.compress_ratio": 4.0},
    ]


def test_grid_is_deterministic():
    a = _walk_o_grid()
    b = _walk_o_grid()
    assert [(p.params, p.summary, p.kill_steps) for p in a.points] == [
        (p.params, p.summary, p.kill_steps) for p in b.points
    ]
    pa = _walk_p_grid()
    pb = _walk_p_grid()
    assert [(p.params, p.summary, p.kill_steps) for p in pa.points] == [
        (p.params, p.summary, p.kill_steps) for p in pb.points
    ]
