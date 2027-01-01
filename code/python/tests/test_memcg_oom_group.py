"""`memory.oom.group`（整组 OOM 击杀，knowledge/04 第 4.5 节）测试。

覆盖：走查 S（整组 OOM 对比单杀）、走查 T（走查 N 场景 + `kill_adj=500` 单杀 / 整组杀）、
`oom_group` 不越过 `kill_adj` 门槛、组杀顺序按 `(-adj, pid)`、what-if `group.<组>.oom_group` bool 轴扫描与非法值、
事件文本 ↔ `cgroup.parse_memory_events` 往返、确定性。
"""
import pytest

from sysperf.cgroup import parse_memory_events
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
    MemcgOomKill,
    MemcgSimulator,
)
from sysperf.memcg_whatif import apply_axes, run_memcg_grid


def _pool(sim):
    """台账不变量：free + Σ存活成员(anon+file) + zram_used 全程守恒。"""
    resident = sum(m.anon_kb + m.file_kb for m in sim.members if not m.killed)
    return sim.free_kb + resident + sim.zram_used_kb


# ---------------------------------------------------------------------------
# 走查 S：组 app 只有 max=1 000（无 high），两次触顶 → 单杀 2 次 vs 整组杀 1 次
# ---------------------------------------------------------------------------


def _s_groups(oom_group):
    return [MemcgGroupConfig("app", high_kb=0, max_kb=1_000, oom_group=oom_group)]


def _s_members():
    return [
        MemcgMember("app_cache_hi", 401, "app", 900, anon_kb=600, state=CACHED),
        MemcgMember("app_cache_lo", 402, "app", 600, anon_kb=600, state=CACHED),
        MemcgMember("app_ui", 403, "app", 300, anon_kb=600, state=ACTIVE),
    ]


S_STEPS = [
    (0, [MemcgCharge(403, anon_kb=100)]),
    (1_000, [MemcgCharge(403, anon_kb=100)]),
    (2_000, []),
]


def _s_config():
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0, kill_adj=500)


def test_oom_group_config_validation():
    g = MemcgGroupConfig("app")
    assert g.oom_group is False
    assert MemcgGroupConfig("app", oom_group=True).oom_group is True
    for bad in (0, 1, "true", None):
        with pytest.raises(ValueError, match="oom_group 必须是 bool"):
            MemcgGroupConfig("app", oom_group=bad)


def test_walkthrough_s_oom_group_vs_single_kill():
    single = MemcgSimulator(_s_groups(False), _s_members(), config=_s_config(), free_kb=3_000)
    r_single = single.run(S_STEPS)
    group = MemcgSimulator(_s_groups(True), _s_members(), config=_s_config(), free_kb=3_000)
    r_group = group.run(S_STEPS)

    # 单杀：两次触顶各杀一个（401 → 402）
    assert [r.groups[0].usage_kb for r in r_single] == [1_300, 800, 800]
    s0, s1, s2 = (r.groups[0] for r in r_single)
    assert (s0.high_hit, s0.max_hit, s0.oom_group_kill) == (False, True, False)
    assert s0.oom_killed == MemcgOomKill(
        ts_ms=0,
        group="app",
        pid=401,
        name="app_cache_hi",
        oom_score_adj=900,
        freed_kb=600,
    )
    assert s0.oom_killed.group_killed_pids == ()
    assert (s0.psi_some_avg10, s0.psi_full_avg10) == (6.0, 0.0)  # direct 15.0 → relieve ×0.4
    assert (r_single[0].free_kb, r_single[0].zram_used_kb) == (3_500, 0)
    assert (s1.max_hit, s1.oom_group_kill) == (True, False)
    assert s1.oom_killed == MemcgOomKill(
        ts_ms=1_000,
        group="app",
        pid=402,
        name="app_cache_lo",
        oom_score_adj=600,
        freed_kb=600,
    )
    assert (s1.psi_some_avg10, s1.psi_full_avg10) == (8.4, 0.0)  # (6.0 + 15.0) × 0.4
    assert (r_single[1].free_kb, r_single[1].zram_used_kb) == (4_000, 0)
    assert (s2.high_hit, s2.max_hit, s2.oom_killed, s2.oom_group_kill) == (
        False,
        False,
        None,
        False,
    )
    assert (s2.psi_some_avg10, s2.psi_full_avg10) == (4.2, 0.0)  # ok 步 ×0.5

    # 整组杀：步 1 触发者 401 + 其余 adj >= 500 的 402 一起杀（403 adj 300 受保护）
    assert [r.groups[0].usage_kb for r in r_group] == [700, 800, 800]
    g0, g1, g2 = (r.groups[0] for r in r_group)
    assert (g0.high_hit, g0.max_hit, g0.oom_group_kill) == (False, True, True)
    assert g0.oom_killed == MemcgOomKill(
        ts_ms=0,
        group="app",
        pid=401,
        name="app_cache_hi",
        oom_score_adj=900,
        freed_kb=1_200,
        group_killed_pids=(402,),
    )
    assert (g0.psi_some_avg10, g0.psi_full_avg10) == (6.0, 0.0)
    assert (r_group[0].free_kb, r_group[0].zram_used_kb) == (4_100, 0)
    # 步 2：usage 800 ≤ max 1 000，不再触顶（单杀版这步还要再杀一个）
    assert (g1.high_hit, g1.max_hit, g1.oom_killed, g1.oom_group_kill) == (
        False,
        False,
        None,
        False,
    )
    assert (g1.psi_some_avg10, g1.psi_full_avg10) == (3.0, 0.0)  # ok 步 ×0.5
    assert (r_group[1].free_kb, r_group[1].zram_used_kb) == (4_000, 0)
    assert (g2.max_hit, g2.oom_killed, g2.psi_some_avg10, g2.psi_full_avg10) == (
        False,
        None,
        1.5,
        0.0,
    )

    assert single.summary() == {
        "steps": 3,
        "free_kb": 4_000,
        "zram_used_kb": 0,
        "zram_peak_kb": 0,
        "groups": {
            "app": {
                "usage_kb": 800,
                "peak_usage_kb": 1_900,
                "high_events": 0,
                "max_events": 2,
                "oom_events": 2,
                "oom_kills": 2,
                "oom_group_kills": 0,
                "throttled_steps": 0,
                "reclaimed_file_kb": 0,
                "swapped_kb": 0,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 0,
                "swap_in_ms": 0.0,
                "swap_in_cost_some": 0.0,
                "psi_some_avg10": 4.2,
                "psi_full_avg10": 0.0,
                "psi_peak_some_avg10": 21.0,
                "psi_peak_full_avg10": 0.0,
                "killed_pids": [401, 402],
            }
        },
    }
    assert group.summary() == {
        "steps": 3,
        "free_kb": 4_000,
        "zram_used_kb": 0,
        "zram_peak_kb": 0,
        "groups": {
            "app": {
                "usage_kb": 800,
                "peak_usage_kb": 1_900,
                "high_events": 0,
                "max_events": 1,
                "oom_events": 1,
                "oom_kills": 2,
                "oom_group_kills": 1,
                "throttled_steps": 0,
                "reclaimed_file_kb": 0,
                "swapped_kb": 0,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 0,
                "swap_in_ms": 0.0,
                "swap_in_cost_some": 0.0,
                "psi_some_avg10": 1.5,
                "psi_full_avg10": 0.0,
                "psi_peak_some_avg10": 15.0,
                "psi_peak_full_avg10": 0.0,
                "killed_pids": [401, 402],
            }
        },
    }

    # 事件计数：oom_kills 按被杀进程数（= len(killed_pids)），oom_group_kill 按「整组杀触发」计
    assert group.events("app") == {
        "low": 0,
        "high": 0,
        "max": 1,
        "oom": 1,
        "oom_kill": 2,
        "oom_group_kill": 1,
    }
    text = group.memory_events_text("app")
    assert text == "low 0\nhigh 0\nmax 1\noom 1\noom_kill 2\noom_group_kill 1\n"
    assert parse_memory_events(text) == group.events("app")
    assert single.events("app") == {
        "low": 0,
        "high": 0,
        "max": 2,
        "oom": 2,
        "oom_kill": 2,
        "oom_group_kill": 0,
    }

    # 成员终态：app_cache_lo 在整组杀里被杀、app_ui 两版都活着
    cache_hi, cache_lo, ui = group.members
    assert (cache_hi.killed, cache_lo.killed, ui.killed) == (True, True, False)
    assert (cache_lo.anon_kb, cache_lo.killed) == (0, True)
    assert (ui.anon_kb, ui.killed) == (800, False)
    assert single.members[1].killed is True
    assert _pool(single) == 4_800
    assert _pool(group) == 4_800

    # 确定性：同参数重跑 summary 逐字段一致
    again = MemcgSimulator(_s_groups(True), _s_members(), config=_s_config(), free_kb=3_000)
    again.run(S_STEPS)
    assert again.summary() == group.summary()


# ---------------------------------------------------------------------------
# 走查 T：走查 N 场景 + kill_adj=500（单杀 2 次 vs 步 3 整组杀 2 个、步 4 只记 oom）
# ---------------------------------------------------------------------------


def _t_groups(oom_group):
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=1_300, oom_group=oom_group)]


def _t_members():
    return [
        MemcgMember("app_ui", 301, "app", 300, anon_kb=400, state=ACTIVE),
        MemcgMember("app_cache", 302, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("app_service", 303, "app", 600, anon_kb=100, file_kb=100, state=CACHED),
    ]


T_STEPS = [
    (0, [MemcgCharge(303, file_kb=300)]),
    (1_000, [MemcgCharge(301, anon_kb=500)]),
    (2_000, [MemcgCharge(301, anon_kb=500)]),
    (3_000, [MemcgCharge(301, anon_kb=100)]),
    (4_000, []),
]


def _t_config():
    return MemcgConfig(zram_limit_kb=400, compress_ratio=2.0, kill_adj=500)


def test_walkthrough_t_oom_group_with_kill_adj_filter():
    single = MemcgSimulator(_t_groups(False), _t_members(), config=_t_config(), free_kb=4_000)
    r_single = single.run(T_STEPS)
    group = MemcgSimulator(_t_groups(True), _t_members(), config=_t_config(), free_kb=4_000)
    r_group = group.run(T_STEPS)

    # 前两步两版一致：步 1 文件页 300、步 2 文件 100 + 换出 app_cache 400
    for sim in (r_single, r_group):
        assert [r.groups[0].usage_kb for r in sim] == [1_000, 1_000, 1_400, 1_500, 1_500]
    assert (r_single[0].groups[0].reclaimed_file_kb, r_single[0].groups[0].swapped_kb) == (300, 0)
    assert (r_single[1].groups[0].reclaimed_file_kb, r_single[1].groups[0].swapped_kb) == (100, 400)
    assert (r_single[1].groups[0].psi_some_avg10, r_single[1].groups[0].psi_full_avg10) == (30.0, 12.0)
    assert (r_single[1].free_kb, r_single[1].zram_used_kb) == (3_800, 200)

    # 单杀：步 3 杀 app_cache（只释放 zram 200），步 4 杀 app_service（释放 zram 50）
    t3s = r_single[2].groups[0]
    assert (t3s.high_hit, t3s.high_throttled, t3s.max_hit, t3s.oom_group_kill) == (
        True,
        True,
        True,
        False,
    )
    assert t3s.oom_killed == MemcgOomKill(
        ts_ms=2_000,
        group="app",
        pid=302,
        name="app_cache",
        oom_score_adj=900,
        freed_kb=200,
    )
    assert (t3s.psi_some_avg10, t3s.psi_full_avg10) == (18.0, 9.6)
    assert (r_single[2].free_kb, r_single[2].zram_used_kb) == (3_550, 50)
    t4s = r_single[3].groups[0]
    assert (t4s.max_hit, t4s.oom_group_kill) == (True, False)
    assert t4s.oom_killed == MemcgOomKill(
        ts_ms=3_000,
        group="app",
        pid=303,
        name="app_service",
        oom_score_adj=600,
        freed_kb=50,
    )
    assert (t4s.psi_some_avg10, t4s.psi_full_avg10) == (13.2, 3.84)
    assert (r_single[3].free_kb, r_single[3].zram_used_kb) == (3_500, 0)
    assert (r_single[4].groups[0].psi_some_avg10, r_single[4].groups[0].psi_full_avg10) == (
        6.6,
        1.92,
    )

    # 整组杀：步 3 触发者 302 + 其余 adj >= 500 的 303 一起杀（共释放 200 + 50 = 250）
    t3g = r_group[2].groups[0]
    assert (t3g.high_hit, t3g.high_throttled, t3g.max_hit, t3g.oom_group_kill) == (
        True,
        True,
        True,
        True,
    )
    assert t3g.oom_killed == MemcgOomKill(
        ts_ms=2_000,
        group="app",
        pid=302,
        name="app_cache",
        oom_score_adj=900,
        freed_kb=250,
        group_killed_pids=(303,),
    )
    assert (t3g.psi_some_avg10, t3g.psi_full_avg10) == (18.0, 9.6)
    assert (r_group[2].free_kb, r_group[2].zram_used_kb) == (3_600, 0)
    # 步 4：usage 1 500 > max 1 300，但存活成员只剩 adj 300 的 app_ui → 只记 oom、不杀、不 relieve
    t4g = r_group[3].groups[0]
    assert (t4g.high_hit, t4g.high_throttled, t4g.max_hit) == (True, True, True)
    assert (t4g.oom_killed, t4g.oom_group_kill) == (None, False)
    assert (t4g.psi_some_avg10, t4g.psi_full_avg10) == (33.0, 9.6)
    assert (r_group[3].free_kb, r_group[3].zram_used_kb) == (3_500, 0)
    assert (r_group[4].groups[0].psi_some_avg10, r_group[4].groups[0].psi_full_avg10) == (
        16.5,
        4.8,
    )

    assert single.summary() == {
        "steps": 5,
        "free_kb": 3_500,
        "zram_used_kb": 0,
        "zram_peak_kb": 250,
        "groups": {
            "app": {
                "usage_kb": 1_500,
                "peak_usage_kb": 1_500,
                "high_events": 4,
                "max_events": 2,
                "oom_events": 2,
                "oom_kills": 2,
                "oom_group_kills": 0,
                "throttled_steps": 2,
                "reclaimed_file_kb": 400,
                "swapped_kb": 500,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 0,
                "swap_in_ms": 0.0,
                "swap_in_cost_some": 0.0,
                "psi_some_avg10": 6.6,
                "psi_full_avg10": 1.92,
                "psi_peak_some_avg10": 45.0,
                "psi_peak_full_avg10": 24.0,
                "killed_pids": [302, 303],
            }
        },
    }
    assert group.summary() == {
        "steps": 5,
        "free_kb": 3_500,
        "zram_used_kb": 0,
        "zram_peak_kb": 250,
        "groups": {
            "app": {
                "usage_kb": 1_500,
                "peak_usage_kb": 1_500,
                "high_events": 4,
                "max_events": 2,
                "oom_events": 2,
                "oom_kills": 2,
                "oom_group_kills": 1,
                "throttled_steps": 2,
                "reclaimed_file_kb": 400,
                "swapped_kb": 500,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 0,
                "swap_in_ms": 0.0,
                "swap_in_cost_some": 0.0,
                "psi_some_avg10": 16.5,
                "psi_full_avg10": 4.8,
                "psi_peak_some_avg10": 45.0,
                "psi_peak_full_avg10": 24.0,
                "killed_pids": [302, 303],
            }
        },
    }
    assert group.events("app") == {
        "low": 0,
        "high": 4,
        "max": 2,
        "oom": 2,
        "oom_kill": 2,
        "oom_group_kill": 1,
    }
    assert single.events("app") == {
        "low": 0,
        "high": 4,
        "max": 2,
        "oom": 2,
        "oom_kill": 2,
        "oom_group_kill": 0,
    }
    # 整组杀步 4 没有可杀对象：两版被杀 pid 集合相同，但 PSI 末态不同（单杀版步 4 有 relieve）
    assert single.summary()["groups"]["app"]["killed_pids"] == [302, 303]
    assert group.summary()["groups"]["app"]["killed_pids"] == [302, 303]
    assert _pool(single) == 5_000
    assert _pool(group) == 5_000


# ---------------------------------------------------------------------------
# 边界：oom_group 不越过 kill_adj；多候选顺序 (-adj, pid)
# ---------------------------------------------------------------------------


def test_oom_group_respects_kill_adj():
    # 只有 adj 300 的 app_ui 存活，低于 kill_adj 500 → 即使 oom_group=True 也不杀
    groups = [MemcgGroupConfig("app", high_kb=0, max_kb=500, oom_group=True)]
    members = [MemcgMember("app_ui", 403, "app", 300, anon_kb=600, state=ACTIVE)]
    sim = MemcgSimulator(
        groups, members, config=MemcgConfig(kill_adj=500), free_kb=3_000
    )
    results = sim.run([(0, [MemcgCharge(403, anon_kb=100)])])
    step = results[0].groups[0]
    assert (step.high_hit, step.max_hit, step.oom_group_kill) == (False, True, False)
    assert step.oom_killed is None
    assert (step.usage_kb, step.psi_some_avg10, step.psi_full_avg10) == (700, 15.0, 0.0)
    assert sim.summary()["groups"]["app"]["killed_pids"] == []
    assert sim.events("app") == {
        "low": 0,
        "high": 0,
        "max": 1,
        "oom": 1,
        "oom_kill": 0,
        "oom_group_kill": 0,
    }
    assert sim.free_kb == 2_900


def test_oom_group_kill_order_and_multiple_members():
    groups = [MemcgGroupConfig("app", high_kb=0, max_kb=500, oom_group=True)]
    members = [
        MemcgMember("victim", 501, "app", 900, anon_kb=50, state=CACHED),
        MemcgMember("mid_b", 503, "app", 700, anon_kb=100, state=CACHED),
        MemcgMember("mid_a", 502, "app", 700, anon_kb=100, state=CACHED),
        MemcgMember("edge", 504, "app", 500, anon_kb=50, state=CACHED),
        MemcgMember("protected", 505, "app", 400, anon_kb=100, state=ACTIVE),
    ]
    sim = MemcgSimulator(
        groups, members, config=MemcgConfig(kill_adj=500), free_kb=5_000
    )
    results = sim.run([(0, [MemcgCharge(501, anon_kb=200)])])
    step = results[0].groups[0]
    assert (step.max_hit, step.oom_group_kill) == (True, True)
    assert step.oom_killed == MemcgOomKill(
        ts_ms=0,
        group="app",
        pid=501,
        name="victim",
        oom_score_adj=900,
        freed_kb=500,
        group_killed_pids=(502, 503, 504),
    )
    assert sim.summary()["groups"]["app"]["killed_pids"] == [501, 502, 503, 504]
    assert sim.summary()["groups"]["app"]["oom_kills"] == 4
    assert sim.summary()["groups"]["app"]["oom_group_kills"] == 1
    assert sim.events("app")["oom_kill"] == 4
    assert sim.events("app")["oom_group_kill"] == 1
    # 低于 kill_adj 的 protected 不参与整组杀；台账守恒（初始 5 000 + 常驻 400）
    assert step.usage_kb == 100
    assert sim.members[4].killed is False
    assert sim.free_kb == 5_300
    assert _pool(sim) == 5_400


# ---------------------------------------------------------------------------
# what-if：group.<组>.oom_group bool 轴
# ---------------------------------------------------------------------------


def test_whatif_oom_group_axis():
    result = run_memcg_grid(
        _s_groups(False),
        _s_members,
        S_STEPS,
        {"group.app.oom_group": [False, True]},
        config=_s_config(),
        free_kb=3_000,
    )
    assert result.axis_names == ("group.app.oom_group",)
    assert result.axis_values == {"group.app.oom_group": (False, True)}
    assert len(result) == 2
    p_false = result.find({"group.app.oom_group": False})
    p_true = result.find({"group.app.oom_group": True})

    assert p_false.kill_steps == (1, 2)
    assert p_false.summary["group.app.max_events"] == 2
    assert p_false.summary["group.app.oom_events"] == 2
    assert p_false.summary["group.app.oom_kills"] == 2
    assert p_false.summary["group.app.oom_group_kills"] == 0
    assert p_false.summary["group.app.psi_some_avg10"] == 4.2
    assert p_false.summary["group.app.psi_peak_some_avg10"] == 21.0
    assert p_false.summary["group.app.killed_pids"] == [401, 402]
    assert p_false.summary["oom_group_kills_total"] == 0
    assert p_false.summary["free_kb"] == 4_000
    assert p_false.summary["free_floor_kb"] == 3_500

    assert p_true.kill_steps == (1,)
    assert p_true.first_oom_kill_step == 1
    assert p_true.summary["group.app.max_events"] == 1
    assert p_true.summary["group.app.oom_events"] == 1
    assert p_true.summary["group.app.oom_kills"] == 2
    assert p_true.summary["group.app.oom_group_kills"] == 1
    assert p_true.summary["group.app.psi_some_avg10"] == 1.5
    assert p_true.summary["group.app.psi_peak_some_avg10"] == 15.0
    assert p_true.summary["group.app.killed_pids"] == [401, 402]
    assert p_true.summary["oom_group_kills_total"] == 1
    assert p_true.summary["free_kb"] == 4_000
    assert p_true.summary["free_floor_kb"] == 4_000

    assert result.values("group.app.oom_group_kills") == [0, 1]
    assert result.marginal("group.app.oom_group", "free_floor_kb") == {
        False: 3_500.0,
        True: 4_000.0,
    }
    assert result.marginal("group.app.oom_group", "group.app.psi_peak_some_avg10") == {
        False: 21.0,
        True: 15.0,
    }
    assert result.best("free_floor_kb", minimize=False) == p_true
    assert result.best("group.app.max_events") == p_true
    assert result.best("group.app.psi_peak_some_avg10") == p_true
    assert result.pareto(("free_floor_kb", "group.app.max_events"), maximize=("free_floor_kb",)) == [
        p_true
    ]

    # apply_axes 支持 bool 替换、不改基准对象；非 bool 值在 apply_axes / 网格前缀两层都被拦下
    groups = _s_groups(False)
    cfg = _s_config()
    new_groups, new_cfg = apply_axes(groups, cfg, {"group.app.oom_group": True})
    assert new_groups[0].oom_group is True
    assert groups[0].oom_group is False
    assert new_cfg is cfg
    with pytest.raises(ValueError, match="oom_group 必须是 bool"):
        apply_axes(groups, cfg, {"group.app.oom_group": 1})
    with pytest.raises(ValueError, match="参数组合 .* 非法: oom_group 必须是 bool"):
        run_memcg_grid(
            groups,
            _s_members,
            S_STEPS,
            {"group.app.oom_group": [1]},
            config=cfg,
            free_kb=3_000,
        )
