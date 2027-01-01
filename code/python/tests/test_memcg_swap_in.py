"""cgroup 侧 zram swap-in（换入缺页 / 换入代价，knowledge/04 第 4.6 节）测试。

覆盖：`swap_in_*` 配置校验与 `swap_in_ms / swap_in_cost_some` 折算、走查 U（组内换入 → 再超 high → 又被换出
的抖动循环）、走查 V（换入预算截断 + 成员顺序 `(-adj, pid)` + 换入解压耗时与 some 代价）、只换入
cached / frozen（跳过 active）、默认预算 0 不换入 / 无候选不触发、`observe → 换出代价 → 换入代价 → relieve`
的 PSI 叠加顺序、what-if `memcg.swap_in_*` 轴扫描与非法值。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgOomKill,
    MemcgMember,
    MemcgSimulator,
)
from sysperf.memcg_whatif import apply_axes, run_memcg_grid


def _pool(sim):
    """台账不变量：free + Σ存活成员(anon+file) + zram_used 全程守恒。"""
    resident = sum(m.anon_kb + m.file_kb for m in sim.members if not m.killed)
    return sim.free_kb + resident + sim.zram_used_kb


# ---------------------------------------------------------------------------
# 配置校验与代价折算
# ---------------------------------------------------------------------------


def test_swap_in_config_and_cost_validation():
    cfg = MemcgConfig()
    assert cfg.swap_in_kb_per_group_per_step == 0
    assert cfg.swap_in_decompress_ms_per_mb == 0.0
    assert cfg.swap_in_cost_some_per_mb == 0.0
    # 默认（系数 0）恒 0.0
    assert cfg.swap_in_ms(400) == 0.0
    assert cfg.swap_in_cost_some(400) == 0.0

    with pytest.raises(ValueError, match="swap_in_kb_per_group_per_step"):
        MemcgConfig(swap_in_kb_per_group_per_step=-1)
    for bad in (-0.1, float("nan")):
        with pytest.raises(ValueError, match="swap_in_decompress_ms_per_mb"):
            MemcgConfig(swap_in_decompress_ms_per_mb=bad)
        with pytest.raises(ValueError, match="swap_in_cost_some_per_mb"):
            MemcgConfig(swap_in_cost_some_per_mb=bad)

    cost = MemcgConfig(
        swap_in_decompress_ms_per_mb=5.12,
        swap_in_cost_some_per_mb=2.56,
    )
    # 5.12 ms/MB → 400 kB = 2.0 ms、300 kB = 1.5 ms、100 kB = 0.5 ms
    assert cost.swap_in_ms(400) == 2.0
    assert cost.swap_in_ms(300) == 1.5
    assert cost.swap_in_ms(100) == 0.5
    assert cost.swap_in_ms(0) == 0.0
    assert cost.swap_in_ms(-100) == 0.0
    # 2.56 点/MB → 400 kB = 1.0、300 kB = 0.75、100 kB = 0.25
    assert cost.swap_in_cost_some(400) == 1.0
    assert cost.swap_in_cost_some(300) == 0.75
    assert cost.swap_in_cost_some(100) == 0.25
    assert cost.swap_in_cost_some(0) == 0.0
    assert cost.swap_in_cost_some(-100) == 0.0


# ---------------------------------------------------------------------------
# 走查 U：组内换入 → 再超 high → 又被换出（组内抖动，3 步）
# ---------------------------------------------------------------------------


def _u_groups():
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=0)]


def _u_members():
    return [MemcgMember("app_cache", 601, "app", 900, anon_kb=800, state=CACHED)]


def _u_config(swap_in_kb_per_group_per_step=300):
    return MemcgConfig(
        zram_limit_kb=600,
        compress_ratio=2.0,
        swap_in_kb_per_group_per_step=swap_in_kb_per_group_per_step,
    )


U_STEPS = [
    (0, [MemcgCharge(601, anon_kb=300)]),
    (1_000, []),
    (2_000, []),
]


def test_walkthrough_u_swap_in_thrash_loop():
    sim = MemcgSimulator(_u_groups(), _u_members(), config=_u_config(), free_kb=3_000)
    results = sim.run(U_STEPS)
    assert [r.groups[0].usage_kb for r in results] == [1_000, 1_000, 1_000]
    assert [r.free_kb for r in results] == [2_750, 2_750, 2_750]
    assert [r.zram_used_kb for r in results] == [50, 50, 50]

    # 步 1（ts=0）：app_cache +300 anon → 1 100 > high 1 000 → 换出 100（压缩块 50）→ 1 000；此时还没有换入
    s0 = results[0].groups[0]
    assert (s0.high_hit, s0.high_throttled, s0.max_hit, s0.oom_killed) == (
        True,
        False,
        False,
        None,
    )
    assert (s0.swapped_kb, s0.swap_in_kb, s0.swap_in_ms, s0.swap_in_cost_some) == (
        100,
        0,
        0.0,
        0.0,
    )
    assert (s0.psi_some_avg10, s0.psi_full_avg10) == (15.0, 0.0)

    # 步 2（ts=1 000）：无 charge，但预算 300 → 从 zram 换回 100（anon 1 000→1 100、swapped 0、zram 0、
    #   free 2 750→2 700）→ 换入视同 charge：1 100 又 > high 1 000 → 再换出 100（zram 50、free 回 2 750）；
    #   连续第 2 个 direct 步 → full 开始累加 12.0
    s1 = results[1].groups[0]
    assert (s1.high_hit, s1.high_throttled, s1.max_hit) == (True, False, False)
    assert (s1.swapped_kb, s1.swap_in_kb, s1.swap_in_ms, s1.swap_in_cost_some) == (
        100,
        100,
        0.0,
        0.0,
    )
    assert (s1.psi_some_avg10, s1.psi_full_avg10) == (30.0, 12.0)

    # 步 3（ts=2 000）：同样的换入 100 → 又换出 100（1 000 → 1 100 → 1 000），抖动每步重复
    s2 = results[2].groups[0]
    assert (s2.high_hit, s2.swapped_kb, s2.swap_in_kb) == (True, 100, 100)
    assert (s2.psi_some_avg10, s2.psi_full_avg10) == (45.0, 24.0)

    # 末尾成员账本：anon 1 000（常驻）+ swapped 100 / zram 50
    assert sim.members[0].anon_kb == 1_000
    assert (sim.members[0].swapped_kb, sim.members[0].zram_kb) == (100, 50)
    # 台账不变量：初始池 3 000 + 800 = 3 800
    assert _pool(sim) == 3_800

    assert sim.summary() == {
        "steps": 3,
        "free_kb": 2_750,
        "zram_used_kb": 50,
        "zram_peak_kb": 50,
        "groups": {
            "app": {
                "usage_kb": 1_000,
                "peak_usage_kb": 1_100,
                "high_events": 3,
                "max_events": 0,
                "oom_events": 0,
                "oom_kills": 0,
                "oom_group_kills": 0,
                "throttled_steps": 0,
                "reclaimed_file_kb": 0,
                "swapped_kb": 300,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 200,
                "swap_in_ms": 0.0,
                "swap_in_cost_some": 0.0,
                "psi_some_avg10": 45.0,
                "psi_full_avg10": 24.0,
                "psi_peak_some_avg10": 45.0,
                "psi_peak_full_avg10": 24.0,
                "killed_pids": [],
            }
        },
    }


# ---------------------------------------------------------------------------
# 走查 V：换入预算截断 + 成员顺序 (-adj, pid) + 解压耗时 / some 代价（4 步）
# ---------------------------------------------------------------------------


def _v_groups():
    return [MemcgGroupConfig("app", high_kb=0, max_kb=0)]


def _v_members():
    # 3 个 cached 成员在 zram 里各有一部分换出页 + 1 个 active 成员（无 zram）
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


def _v_config(swap_in_kb_per_group_per_step=400):
    return MemcgConfig(
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        swap_in_kb_per_group_per_step=swap_in_kb_per_group_per_step,
        swap_in_decompress_ms_per_mb=5.12,
        swap_in_cost_some_per_mb=2.56,
    )


V_STEPS = [
    (0, []),
    (1_000, []),
    (2_000, []),
    (3_000, []),
]


def test_walkthrough_v_swap_in_budget_order_and_cost():
    sim = MemcgSimulator(_v_groups(), _v_members(), config=_v_config(), free_kb=4_000)
    results = sim.run(V_STEPS)
    # 步 2：app_a 取完剩余 200（zram 剩 100 全释放）→ 预算剩 200 给 app_b（截断 200，释放 100）
    # 步 3：app_b 取完剩余 100（释放 50）→ app_c 取完 200（释放 100），共 300
    assert [r.groups[0].swap_in_kb for r in results] == [400, 400, 300, 0]
    assert [r.groups[0].swap_in_ms for r in results] == [2.0, 2.0, 1.5, 0.0]
    assert [r.groups[0].swap_in_cost_some for r in results] == [1.0, 1.0, 0.75, 0.0]
    assert [r.groups[0].usage_kb for r in results] == [1_200, 1_600, 1_900, 1_900]
    assert [r.free_kb for r in results] == [3_800, 3_600, 3_450, 3_450]
    assert [r.zram_used_kb for r in results] == [350, 150, 0, 0]

    # PSI：无限额 → 每步先 ok（×0.5），再叠换入代价 1.0 / 1.0 / 0.75
    #   步 1：0 → ok 0.0 → +1.0 = 1.0（峰值 1.0）
    #   步 2：1.0 → ok 0.5 → +1.0 = 1.5（峰值 1.5）
    #   步 3：1.5 → ok 0.75 → +0.75 = 1.5（峰值仍 1.5）
    #   步 4：未换入、未 charge → 纯 ok 步：1.5 → 0.75
    assert [r.groups[0].psi_some_avg10 for r in results] == [1.0, 1.5, 1.5, 0.75]
    assert all(r.groups[0].psi_full_avg10 == 0.0 for r in results)
    assert all(
        (r.groups[0].high_hit, r.groups[0].max_hit, r.groups[0].oom_killed)
        == (False, False, None)
        for r in results
    )
    assert results[0].groups[0].high_throttled is False

    # 成员末尾账本：换入的页全部回到 anon，zram 清零
    assert [
        (m.name, m.anon_kb, m.swapped_kb, m.zram_kb) for m in sim.members
    ] == [
        ("app_a", 800, 0, 0),
        ("app_b", 400, 0, 0),
        ("app_c", 200, 0, 0),
        ("app_ui", 500, 0, 0),
    ]
    # 台账不变量：初始池 4 000 + 初始常驻 800 + 初始 zram 550 = 5 350
    assert _pool(sim) == 5_350

    assert sim.summary() == {
        "steps": 4,
        "free_kb": 3_450,
        "zram_used_kb": 0,
        "zram_peak_kb": 550,
        "groups": {
            "app": {
                "usage_kb": 1_900,
                "peak_usage_kb": 1_900,
                "high_events": 0,
                "max_events": 0,
                "oom_events": 0,
                "oom_kills": 0,
                "oom_group_kills": 0,
                "throttled_steps": 0,
                "reclaimed_file_kb": 0,
                "swapped_kb": 0,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 1_100,
                "swap_in_ms": 5.5,
                "swap_in_cost_some": 2.75,
                "psi_some_avg10": 0.75,
                "psi_full_avg10": 0.0,
                "psi_peak_some_avg10": 1.5,
                "psi_peak_full_avg10": 0.0,
                "killed_pids": [],
            }
        },
    }


# ---------------------------------------------------------------------------
# 边界：只换入 cached / frozen（跳过 active）；默认预算 0 不换入；无候选不触发
# ---------------------------------------------------------------------------


def test_swap_in_skips_active_members():
    groups = [MemcgGroupConfig("app")]
    members = [
        MemcgMember(
            "idle", 801, "app", 900, anon_kb=0, state=CACHED, swapped_kb=200, zram_kb=100
        ),
        # 即使 adj 更高、zram 里也有块，active 成员不在换入候选里（与 _reclaim 的 anon 候选口径一致）
        MemcgMember(
            "active", 802, "app", 950, anon_kb=300, state=ACTIVE, swapped_kb=200, zram_kb=100
        ),
    ]
    config = MemcgConfig(
        zram_limit_kb=1_000,
        compress_ratio=2.0,
        swap_in_kb_per_group_per_step=1_000,
    )
    sim = MemcgSimulator(groups, members, config=config, free_kb=4_000)
    results = sim.run([(0, [])])
    step = results[0].groups[0]
    assert step.swap_in_kb == 200
    assert (step.usage_kb, step.high_hit, step.max_hit) == (500, False, False)
    idle, active = sim.members
    assert (idle.anon_kb, idle.swapped_kb, idle.zram_kb) == (200, 0, 0)
    assert (active.anon_kb, active.swapped_kb, active.zram_kb) == (300, 200, 100)
    assert (sim.free_kb, sim.zram_used_kb, sim.zram_peak_kb) == (3_900, 100, 200)
    # 台账不变量：初始池 4 000 + 常驻 300 + zram 200 = 4 500
    assert _pool(sim) == 4_500


def test_swap_in_disabled_by_default_and_no_candidates():
    # 预算 0（默认）：即使有成员在 zram 里也不换入，账本与旧行为一致
    sim = MemcgSimulator(
        _v_groups(),
        _v_members(),
        config=_v_config(swap_in_kb_per_group_per_step=0),
        free_kb=4_000,
    )
    results = sim.run([(0, []), (1_000, [])])
    for r in results:
        step = r.groups[0]
        assert (step.swap_in_kb, step.swap_in_ms, step.swap_in_cost_some) == (0, 0.0, 0.0)
        assert (step.high_hit, step.max_hit) == (False, False)
        assert (step.psi_some_avg10, step.psi_full_avg10) == (0.0, 0.0)
    assert (sim.free_kb, sim.zram_used_kb, sim.zram_peak_kb) == (4_000, 550, 550)
    assert [(m.anon_kb, m.swapped_kb, m.zram_kb) for m in sim.members] == [
        (200, 600, 300),
        (100, 300, 150),
        (0, 200, 100),
        (500, 0, 0),
    ]
    app = sim.summary()["groups"]["app"]
    assert (app["swap_in_kb"], app["swap_in_ms"], app["swap_in_cost_some"]) == (0, 0.0, 0.0)
    assert _pool(sim) == 5_350

    # 预算 > 0 但没有任何成员在 zram 里 → 不换入、不触发限额检查（PSI 走 ok 步）
    sim2 = MemcgSimulator(
        [MemcgGroupConfig("app")],
        [MemcgMember("app_ui", 705, "app", 300, anon_kb=500, state=ACTIVE)],
        config=_v_config(),
        free_kb=1_000,
    )
    r2 = sim2.run([(0, []), (1_000, [])])
    assert [r.groups[0].swap_in_kb for r in r2] == [0, 0]
    assert [r.groups[0].psi_some_avg10 for r in r2] == [0.0, 0.0]
    assert sim2.summary()["groups"]["app"]["swap_in_kb"] == 0
    assert (sim2.free_kb, sim2.zram_used_kb) == (1_000, 0)


# ---------------------------------------------------------------------------
# PSI 叠加顺序：observe(direct) → add_some(换出代价) → add_some(换入代价) → relieve(kill)
# ---------------------------------------------------------------------------


def test_swap_in_cost_added_before_relieve_in_kill_step():
    groups = [MemcgGroupConfig("app", high_kb=0, max_kb=600)]
    members = [
        MemcgMember(
            "app_cache", 901, "app", 900, anon_kb=300, state=CACHED, swapped_kb=200, zram_kb=100
        ),
        MemcgMember("app_ui", 902, "app", 300, anon_kb=400, state=ACTIVE),
    ]
    config = MemcgConfig(
        zram_limit_kb=100,
        compress_ratio=2.0,
        kill_adj=500,
        compress_ms_per_mb=5.12,
        swap_cost_some_per_mb=2.56,
        swap_in_kb_per_group_per_step=200,
        swap_in_decompress_ms_per_mb=5.12,
        swap_in_cost_some_per_mb=2.56,
    )
    sim = MemcgSimulator(groups, members, config=config, free_kb=3_000)
    results = sim.run([(0, [MemcgCharge(902, anon_kb=100)]), (1_000, [])])

    # 步 1：app_ui +100 → 800（free 3 000 → 2 900）；换入 app_cache 全部 200（zram 100 → 0、free → 2 800）→ usage 1 000；
    #   1 000 > max 600 → 回收 400：zram 上限 100 → 最多换出 200 原始页（释放压缩块 100、净释放 100）→ usage 800；
    #   仍 > max → 组内 OOM 杀 app_cache（只剩 anon 300 + zram 100 → freed 400）
    s0 = results[0].groups[0]
    assert (s0.high_hit, s0.high_throttled, s0.max_hit, s0.oom_group_kill) == (
        False,
        False,
        True,
        False,
    )
    assert (s0.swapped_kb, s0.compress_ms, s0.swap_cost_some) == (200, 1.0, 0.5)
    assert s0.oom_killed == MemcgOomKill(
        ts_ms=0,
        group="app",
        pid=901,
        name="app_cache",
        oom_score_adj=900,
        freed_kb=400,
    )
    assert (s0.swap_in_kb, s0.swap_in_ms, s0.swap_in_cost_some) == (200, 1.0, 0.5)
    # PSI：direct 15.0 → +换出代价 0.5 = 15.5 → +换入代价 0.5 = 16.0（峰值 16.0）→ relieve ×0.4 = 6.4
    #   （若顺序反了先 relieve 再叠代价会得 15.0×0.4 + 0.5 + 0.5 = 7.0）
    assert (s0.psi_some_avg10, s0.psi_full_avg10) == (6.4, 0.0)
    assert (results[0].free_kb, results[0].zram_used_kb) == (3_300, 0)

    # 步 2：无 charge、无换入候选（app_cache 已被杀）→ ok 步：6.4 × 0.5 = 3.2
    s1 = results[1].groups[0]
    assert (s1.swap_in_kb, s1.swap_in_ms, s1.swap_in_cost_some) == (0, 0.0, 0.0)
    assert (s1.psi_some_avg10, s1.psi_full_avg10) == (3.2, 0.0)
    assert (results[1].free_kb, results[1].zram_used_kb) == (3_300, 0)

    assert sim.summary() == {
        "steps": 2,
        "free_kb": 3_300,
        "zram_used_kb": 0,
        "zram_peak_kb": 100,
        "groups": {
            "app": {
                "usage_kb": 500,
                "peak_usage_kb": 1_000,
                "high_events": 0,
                "max_events": 1,
                "oom_events": 1,
                "oom_kills": 1,
                "oom_group_kills": 0,
                "throttled_steps": 0,
                "reclaimed_file_kb": 0,
                "swapped_kb": 200,
                "compress_ms": 1.0,
                "swap_cost_some": 0.5,
                "swap_in_kb": 200,
                "swap_in_ms": 1.0,
                "swap_in_cost_some": 0.5,
                "psi_some_avg10": 3.2,
                "psi_full_avg10": 0.0,
                "psi_peak_some_avg10": 16.0,
                "psi_peak_full_avg10": 0.0,
                "killed_pids": [901],
            }
        },
    }
    # 初始池 3 000 + 常驻 700 + zram 100 = 3 800
    assert _pool(sim) == 3_800


# ---------------------------------------------------------------------------
# what-if：memcg.swap_in_* 轴（预算轴 / 解压耗时轴 × some 代价轴）
# ---------------------------------------------------------------------------


def test_whatif_swap_in_budget_axis():
    result = run_memcg_grid(
        _u_groups(),
        _u_members,
        U_STEPS,
        {"memcg.swap_in_kb_per_group_per_step": [0, 100, 300]},
        config=_u_config(0),
        free_kb=3_000,
    )
    assert len(result) == 3
    assert result.axis_names == ("memcg.swap_in_kb_per_group_per_step",)
    # 预算 0：换入 0、只触发 1 次 high（步 1）、PSI 衰减到 3.75；预算 100 / 300：换入 200、high 3 次、some 45.0 / full 24.0
    assert result.values("group.app.swap_in_kb") == [0, 200, 200]
    assert result.values("group.app.high_events") == [1, 3, 3]
    assert result.values("group.app.swapped_kb") == [100, 300, 300]
    assert result.values("group.app.psi_some_avg10") == [3.75, 45.0, 45.0]
    assert result.values("group.app.psi_full_avg10") == [0.0, 24.0, 24.0]
    assert result.values("swap_in_kb_total") == [0, 200, 200]
    assert result.values("free_floor_kb") == [2_750, 2_750, 2_750]

    assert result.marginal("memcg.swap_in_kb_per_group_per_step", "group.app.high_events") == {
        0: 1.0,
        100: 3.0,
        300: 3.0,
    }
    assert result.marginal("memcg.swap_in_kb_per_group_per_step", "swapped_kb_total") == {
        0: 100.0,
        100: 300.0,
        300: 300.0,
    }
    best = result.best("group.app.psi_some_avg10")
    assert best.params == {"memcg.swap_in_kb_per_group_per_step": 0}
    front = result.pareto(("group.app.high_events", "group.app.psi_some_avg10"))
    assert [p.params["memcg.swap_in_kb_per_group_per_step"] for p in front] == [0]
    p100 = result.find({"memcg.swap_in_kb_per_group_per_step": 100})
    assert p100.summary["group.app.swap_in_kb"] == 200
    assert p100.summary["group.app.psi_peak_full_avg10"] == 24.0


def test_whatif_swap_in_cost_axes():
    result = run_memcg_grid(
        _v_groups(),
        _v_members,
        V_STEPS,
        {
            "memcg.swap_in_decompress_ms_per_mb": [0.0, 5.12],
            "memcg.swap_in_cost_some_per_mb": [0.0, 2.56],
        },
        config=_v_config(),
        free_kb=4_000,
    )
    assert len(result) == 4
    assert result.values("group.app.swap_in_kb") == [1_100, 1_100, 1_100, 1_100]
    assert result.values("swap_in_kb_total") == [1_100, 1_100, 1_100, 1_100]
    # 解压耗时轴只动 swap_in_ms_total；some 代价轴只动 swap_in_cost_some_total / PSI
    assert result.values("swap_in_ms_total") == [0.0, 0.0, 5.5, 5.5]
    assert result.values("swap_in_cost_some_total") == [0.0, 2.75, 0.0, 2.75]
    assert result.values("group.app.psi_some_avg10") == [0.0, 0.75, 0.0, 0.75]
    assert result.values("group.app.psi_peak_some_avg10") == [0.0, 1.5, 0.0, 1.5]
    assert result.values("free_floor_kb") == [3_450, 3_450, 3_450, 3_450]
    p_both = result.find(
        {"memcg.swap_in_decompress_ms_per_mb": 5.12, "memcg.swap_in_cost_some_per_mb": 2.56}
    )
    assert p_both.summary["group.app.swap_in_ms"] == 5.5
    assert p_both.summary["group.app.swap_in_cost_some"] == 2.75
    assert result.marginal("memcg.swap_in_decompress_ms_per_mb", "swap_in_ms_total") == {
        0.0: 0.0,
        5.12: 5.5,
    }
    assert result.marginal("memcg.swap_in_cost_some_per_mb", "swap_in_cost_some_total") == {
        0.0: 0.0,
        2.56: 2.75,
    }
    best = result.best("swap_in_cost_some_total")
    assert best.params == {
        "memcg.swap_in_decompress_ms_per_mb": 0.0,
        "memcg.swap_in_cost_some_per_mb": 0.0,
    }


def test_whatif_swap_in_axis_validation():
    groups, config = apply_axes(
        _u_groups(), _u_config(0), {"memcg.swap_in_kb_per_group_per_step": 300}
    )
    assert config.swap_in_kb_per_group_per_step == 300
    assert config.swap_in_decompress_ms_per_mb == 0.0
    assert groups[0].high_kb == 1_000
    with pytest.raises(ValueError, match="swap_in_kb_per_group_per_step"):
        apply_axes(_u_groups(), _u_config(0), {"memcg.swap_in_kb_per_group_per_step": -1})
    with pytest.raises(ValueError, match="swap_in_decompress_ms_per_mb"):
        apply_axes(_u_groups(), _u_config(0), {"memcg.swap_in_decompress_ms_per_mb": -0.5})
    with pytest.raises(ValueError, match="参数组合"):
        run_memcg_grid(
            _u_groups(),
            _u_members,
            U_STEPS,
            {"memcg.swap_in_cost_some_per_mb": [-2.56]},
            config=_u_config(0),
            free_kb=3_000,
        )
