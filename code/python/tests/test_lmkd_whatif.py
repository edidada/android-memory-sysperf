"""LMKD 参数联合 what-if 扫描（lmkd_whatif.run_grid / make_config / WhatIfResult）自测。

对应知识点：knowledge/12 第 7.8 节、knowledge/02 第 4.4 节。走查 D 的数字均按
reclaim_sim.step() / LmkdStrategy.decide() 逐行手算。
"""
from dataclasses import replace

import pytest

from sysperf.freezer_model import CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import (
    canonical_axis_name,
    make_config,
    metric_value,
    normalize_axis,
    run_grid,
)
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess


def _base_config() -> SimConfig:
    """2×2 走查用的基准配置（knowledge/12 7.8 节走查 D）。"""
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


def _factory():
    return [
        SimProcess("com.example.cached", 100, 900, anon_kb=0, file_kb=1000, state=CACHED)
    ]


STEPS = [(0, 350), (1_000, 350)]
GRID_AXES = {
    "backpressure.some_threshold": (40.0, 6.0),
    "ro.lmk.thrashing_limit": (50.0, 300.0),
}


# ---------------------------------------------------------------------------
# 轴名归一 / make_config
# ---------------------------------------------------------------------------


def test_axis_name_normalization_and_make_config():
    assert normalize_axis("ro.lmk.thrashing_limit") == ("lmkd", "thrashing_limit")
    assert normalize_axis("lmkd.lowmem_min_oom_score") == ("lmkd", "lowmem_min_oom_score")
    assert normalize_axis("backpressure.target_margin_kb") == (
        "backpressure",
        "target_margin_kb",
    )
    assert canonical_axis_name("ro.lmk.medium") == "lmkd.medium_adj"
    assert canonical_axis_name("backpressure.some_threshold") == "backpressure.some_threshold"
    for bad in ("", "foo", "lmkd.nope", "backpressure.nope", "ro.lmk.nope"):
        with pytest.raises(ValueError):
            normalize_axis(bad)

    base = _base_config()
    cfg = make_config(
        base,
        {
            "ro.lmk.thrashing_limit": 250.0,
            "lmkd.swap_compression_ratio": 2.0,
            "backpressure.target_margin_kb": 0,
        },
    )
    assert cfg.lmkd is not None and cfg.psi_backpressure is not None
    assert cfg.lmkd.thrashing_limit == 250.0
    assert cfg.lmkd.swap_compression_ratio == 2.0
    assert cfg.psi_backpressure.target_margin_kb == 0
    # base 是 frozen，不被修改；未涉及的字段保持原值
    assert base.lmkd.thrashing_limit == 100.0
    assert base.psi_backpressure.target_margin_kb == 200
    assert cfg.psi_backpressure.some_threshold == 40.0
    # LmkdConfig 字段校验在 replace 时立即触发
    with pytest.raises(ValueError, match="lowmem_min_oom_score"):
        make_config(base, {"lmkd.lowmem_min_oom_score": 150})


def test_make_config_requires_base_sections():
    base = _base_config()
    with pytest.raises(ValueError, match="lmkd"):
        make_config(replace(base, lmkd=None), {"lmkd.thrashing_limit": 50.0})
    with pytest.raises(ValueError, match="psi_backpressure"):
        make_config(replace(base, psi_backpressure=None), {"backpressure.some_threshold": 20.0})


# ---------------------------------------------------------------------------
# run_grid 校验
# ---------------------------------------------------------------------------


def test_run_grid_rejects_bad_axes():
    base = _base_config()
    with pytest.raises(ValueError, match="axes 不能为空"):
        run_grid(base, _factory, STEPS, {}, free_kb=600)
    with pytest.raises(ValueError, match="取值不能为空"):
        run_grid(base, _factory, STEPS, {"lmkd.thrashing_limit": ()}, free_kb=600)
    with pytest.raises(ValueError, match="无法识别"):
        run_grid(base, _factory, STEPS, {"kill_timeout": (0,)}, free_kb=600)
    with pytest.raises(ValueError, match="重复"):
        run_grid(
            base,
            _factory,
            STEPS,
            {"lmkd.thrashing_limit": (50.0,), "ro.lmk.thrashing_limit": (300.0,)},
            free_kb=600,
        )
    with pytest.raises(ValueError, match="max_points"):
        run_grid(
            base,
            _factory,
            STEPS,
            {
                "lmkd.thrashing_limit": (50.0, 300.0),
                "lmkd.psi_partial_stall_ms": (50.0, 60.0, 70.0),
            },
            free_kb=600,
            max_points=4,
        )
    with pytest.raises(ValueError, match="lmkd"):
        run_grid(
            replace(base, lmkd=None),
            _factory,
            STEPS,
            {"lmkd.thrashing_limit": (50.0,)},
            free_kb=600,
        )
    with pytest.raises(ValueError, match="psi_backpressure"):
        run_grid(
            replace(base, psi_backpressure=None),
            _factory,
            STEPS,
            {"backpressure.some_threshold": (20.0,)},
            free_kb=600,
        )


def test_run_grid_wraps_invalid_combination():
    base = _base_config()
    with pytest.raises(ValueError, match="参数组合") as exc_lmkd:
        run_grid(base, _factory, STEPS, {"lmkd.lowmem_min_oom_score": (150,)}, free_kb=600)
    assert "lowmem_min_oom_score" in str(exc_lmkd.value)
    with pytest.raises(ValueError, match="参数组合") as exc_bp:
        run_grid(base, _factory, STEPS, {"backpressure.some_threshold": (150.0,)}, free_kb=600)
    assert "some_threshold" in str(exc_bp.value)


# ---------------------------------------------------------------------------
# 走查 D：2×2 联合网格手算
# ---------------------------------------------------------------------------


def test_joint_grid_hand_traced_4_points():
    base = _base_config()
    result = run_grid(base, _factory, STEPS, GRID_AXES, free_kb=600)

    assert result.axis_names == ("backpressure.some_threshold", "lmkd.thrashing_limit")
    assert result.axis_values == {
        "backpressure.some_threshold": (40.0, 6.0),
        "lmkd.thrashing_limit": (50.0, 300.0),
    }
    assert len(result) == 4
    # 网格按轴顺序展开：第一轴最慢
    assert [p.params for p in result.points] == [
        {"backpressure.some_threshold": 40.0, "lmkd.thrashing_limit": 50.0},
        {"backpressure.some_threshold": 40.0, "lmkd.thrashing_limit": 300.0},
        {"backpressure.some_threshold": 6.0, "lmkd.thrashing_limit": 50.0},
        {"backpressure.some_threshold": 6.0, "lmkd.thrashing_limit": 300.0},
    ]

    no_bp_low_limit, no_bp_high_limit, bp_low_limit, bp_high_limit = result.points

    # --- A=40（反压不触发）× B=50（thrashing_limit 低）：第 2 步 direct 步 pgscan 增量 700 / pgsteal 增量 350
    #     → thrashing 100.0 > 50 → MEDIUM 放行杀进程 ---
    s = no_bp_low_limit.summary
    assert s["steps"] == 2 and s["ok_steps"] == 0 and s["kswapd_steps"] == 0
    assert s["direct_reclaim_steps"] == 2
    assert s["reclaimed_file_kb"] == 600  # 250 + 350
    assert s["swapped_kb"] == 0 and s["zram_used_kb"] == 0
    assert s["min_free_kb"] == 500  # 第 1 步回收后 500；第 2 步 kill 后 500 + 400 = 900
    assert s["blocked_steps"] == 0
    assert s["kills"] == 1 and s["lmkd_kills"] == 1 and s["alive"] == 0
    assert s["killed_names"] == ["com.example.cached"]
    assert s["lmkd_reason_counts"] == {"reclaim_effective": 1, "killed": 1}
    assert s["lmkd_peak_level"] == "medium"
    assert s["lmkd_thrashing_source"] == "pgscan"
    assert s["lmkd_thrashing_steps"] == 1 and s["lmkd_max_thrashing_pct"] == 100.0
    assert s["lmkd_lowmem_steps"] == 0 and s["lmkd_min_available_kb"] == 900
    assert s["backpressure_steps"] == 0 and s["backpressure_file_kb"] == 0
    assert s["evicted_file_kb"] == 0
    assert s["psi_peak_some_avg10"] == 30.0
    assert s["psi_some_avg10"] == 12.0  # kill 后 relieve：30.0 × 0.4
    assert s["psi_full_avg10"] == 0.0 and s["psi_triggered_steps"] == 0
    assert no_bp_low_limit.kill_steps == (2,) and no_bp_low_limit.first_kill_step == 2

    # --- A=40 × B=300：同样的 thrashing 100.0 没超过 300 → reclaim_effective，不杀 ---
    s = no_bp_high_limit.summary
    assert s["direct_reclaim_steps"] == 2 and s["reclaimed_file_kb"] == 600
    assert s["blocked_steps"] == 0
    assert s["kills"] == 0 and s["lmkd_kills"] == 0 and s["alive"] == 1
    assert s["lmkd_reason_counts"] == {"reclaim_effective": 2}
    assert s["lmkd_thrashing_steps"] == 0 and s["lmkd_max_thrashing_pct"] == 100.0
    assert s["evicted_file_kb"] == 600
    assert s["psi_some_avg10"] == 30.0 and s["psi_peak_some_avg10"] == 30.0
    assert s["backpressure_steps"] == 0
    assert no_bp_high_limit.kill_steps == () and no_bp_high_limit.first_kill_step is None

    # --- A=6（反压触发，target = 500 + 200 = 700）：第 1 步 direct 后反压再回收 200（reclaimed 250+200=450），
    #     第 2 步变成 kswapd 步 → pgscan 与 pgsteal 同步 +350 → thrashing 0 → 无论 B 多少都不杀 ---
    for point, limit in ((bp_low_limit, 50.0), (bp_high_limit, 300.0)):
        assert point.params["lmkd.thrashing_limit"] == limit
        s = point.summary
        assert s["steps"] == 2 and s["ok_steps"] == 0
        assert s["kswapd_steps"] == 1 and s["direct_reclaim_steps"] == 1
        assert s["reclaimed_file_kb"] == 800  # 450 + 350
        assert s["backpressure_steps"] == 2
        assert s["backpressure_file_kb"] == 400  # 200 + 200
        assert s["backpressure_swapped_kb"] == 0
        assert s["min_free_kb"] == 700
        assert s["blocked_steps"] == 0
        assert s["kills"] == 0 and s["lmkd_kills"] == 0 and s["alive"] == 1
        assert s["lmkd_reason_counts"] == {"reclaim_effective": 2}
        assert s["lmkd_thrashing_steps"] == 0 and s["lmkd_max_thrashing_pct"] == 0.0
        assert s["evicted_file_kb"] == 800
        assert s["psi_some_avg10"] == 23.0 and s["psi_peak_some_avg10"] == 23.0
        assert s["lmkd_min_available_kb"] == 900
        assert point.kill_steps == () and point.first_kill_step is None


# ---------------------------------------------------------------------------
# WhatIfResult：主效应 / 交叉表 / best / find / rows
# ---------------------------------------------------------------------------


def test_joint_grid_marginal_and_pivot_expose_interaction():
    result = run_grid(_base_config(), _factory, STEPS, GRID_AXES, free_kb=600)

    # 主效应（单轴均值）看起来“两个轴都各降一半”
    assert result.marginal("backpressure.some_threshold", "kills") == {40.0: 0.5, 6.0: 0.0}
    assert result.marginal("lmkd.thrashing_limit", "kills") == {50.0: 0.5, 300.0: 0.0}
    # 交叉表揭示真相：只有 (40.0, 50.0) 这一格杀进程；反压阈值调到 6.0 后 thrashing_limit=50 也不再杀
    assert result.pivot("backpressure.some_threshold", "lmkd.thrashing_limit", "kills") == {
        (40.0, 50.0): 1.0,
        (40.0, 300.0): 0.0,
        (6.0, 50.0): 0.0,
        (6.0, 300.0): 0.0,
    }
    # 反压的“代价”体现在回收量上：反压触发后总回收文件页多 200 kB
    assert result.marginal("backpressure.some_threshold", "reclaimed_file_kb") == {
        40.0: 600.0,
        6.0: 800.0,
    }
    assert result.pivot("backpressure.some_threshold", "lmkd.thrashing_limit", "reclaimed_file_kb") == {
        (40.0, 50.0): 600.0,
        (40.0, 300.0): 600.0,
        (6.0, 50.0): 800.0,
        (6.0, 300.0): 800.0,
    }
    # ro.lmk.* 写法在查询里同样可用
    assert result.marginal("ro.lmk.thrashing_limit", "kills") == {50.0: 0.5, 300.0: 0.0}

    # 派生指标：first_kill_step 用来比“谁先杀”（无 kill 为 None → 不能直接进 marginal）
    assert result.values("first_kill_step") == [2, None, None, None]
    assert result.values("kill_steps") == [1, 0, 0, 0]
    assert metric_value(result.points[0], "psi_kills") == 0
    with pytest.raises(ValueError, match="不是数值"):
        result.marginal("backpressure.some_threshold", "first_kill_step")
    with pytest.raises(ValueError, match="未知轴"):
        result.marginal("lmkd.kill_timeout_ms", "kills")
    with pytest.raises(ValueError, match="两个不同的轴"):
        result.pivot("lmkd.thrashing_limit", "ro.lmk.thrashing_limit", "kills")
    with pytest.raises(ValueError, match="未知指标"):
        metric_value(result.points[0], "no_such_metric")


def test_grid_best_metric_selection():
    result = run_grid(_base_config(), _factory, STEPS, GRID_AXES, free_kb=600)
    assert result.best("kills", minimize=True).params == {
        "backpressure.some_threshold": 40.0,
        "lmkd.thrashing_limit": 300.0,
    }
    assert result.best("kills", minimize=False).params == {
        "backpressure.some_threshold": 40.0,
        "lmkd.thrashing_limit": 50.0,
    }
    # 并列最优取先出现的点：kills=0 有三个点，第一个是 (40.0, 300.0)
    assert result.best("lmkd_kills", minimize=True).params["lmkd.thrashing_limit"] == 300.0
    with pytest.raises(ValueError, match="None"):
        result.best("first_kill_step")
    with pytest.raises(ValueError, match="未知指标"):
        result.best("nope")


def test_grid_find_and_rows():
    result = run_grid(_base_config(), _factory, STEPS, GRID_AXES, free_kb=600)
    point = result.find({"ro.lmk.thrashing_limit": 50.0, "backpressure.some_threshold": 40.0})
    assert point.kill_steps == (2,)
    # 部分匹配必须唯一，否则提示补全剩余轴
    with pytest.raises(ValueError, match="补全"):
        result.find({"lmkd.thrashing_limit": 50.0})
    with pytest.raises(ValueError, match="未知轴"):
        result.find({"lmkd.kill_timeout_ms": 0})
    with pytest.raises(KeyError):
        result.find({"lmkd.thrashing_limit": 123.0, "backpressure.some_threshold": 40.0})

    rows = result.rows(["kills", "first_kill_step", "backpressure_steps"])
    assert rows[0] == {
        "backpressure.some_threshold": 40.0,
        "lmkd.thrashing_limit": 50.0,
        "kills": 1,
        "first_kill_step": 2,
        "backpressure_steps": 0,
    }
    assert rows[2] == {
        "backpressure.some_threshold": 6.0,
        "lmkd.thrashing_limit": 50.0,
        "kills": 0,
        "first_kill_step": None,
        "backpressure_steps": 2,
    }


def test_grid_is_deterministic_and_builds_fresh_processes():
    created = []

    def factory():
        procs = _factory()
        created.append(procs[0])
        return procs

    first = run_grid(_base_config(), factory, STEPS, GRID_AXES, free_kb=600)
    assert len(created) == 4
    assert len({id(p) for p in created}) == 4
    # 每个点各用各的进程对象，不会出现“第 1 点杀完、后续点没进程”的串扰
    assert [p.summary["alive"] for p in first.points] == [0, 1, 1, 1]

    second = run_grid(_base_config(), factory, STEPS, GRID_AXES, free_kb=600)
    assert [p.summary for p in first.points] == [p.summary for p in second.points]
    assert [p.kill_steps for p in first.points] == [p.kill_steps for p in second.points]
    assert len(created) == 8


def test_single_axis_sweep_matches_joint_grid_projection():
    base = _base_config()
    single = run_grid(
        base, _factory, STEPS, {"ro.lmk.thrashing_limit": (50.0, 300.0)}, free_kb=600
    )
    assert single.axis_names == ("lmkd.thrashing_limit",)
    assert [p.summary["kills"] for p in single.points] == [1, 0]
    joint = run_grid(base, _factory, STEPS, GRID_AXES, free_kb=600)
    for p in single.points:
        limit = p.params["lmkd.thrashing_limit"]
        # 单轴扫描等价于联合网格里“其它轴固定在 base 取值（some_threshold=40.0）”那一列
        assert p.summary == joint.find(
            {"lmkd.thrashing_limit": limit, "backpressure.some_threshold": 40.0}
        ).summary
