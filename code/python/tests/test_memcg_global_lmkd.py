"""整机联动层的 LMKD 兜底：整机回收（+ 换出代价）后仍补不满 min 水位 → 跨组杀进程（knowledge/04 第 4.14 节，7.29）。

覆盖：`LinkLmkdConfig`（`min_adj` / `kill_timeout_ms` / `kill_heaviest`，加在 `GlobalLinkConfig` 字段表末尾、
默认 None 不做杀进程）、`GlobalLinkKill`，以及走查 CH（单步补不满 min → LMKD 杀掉 `adj >= min_adj` 的成员、
整机 some 经 relieve 由 15.0 → 6.0、`under_min_kb` 归零）、走查 CI（冷却 `kill_timeout_ms` 挡住第二步 →
`blocked_reason="kill_timeout"`、`under_min_kb=100` 连续 2 步 direct 把 full 推到 12.0，ts 1000 再杀第二个成员
补满 min → some/full 14.4 / 4.8）、走查 CJ（`no_victim`：没有 `adj >= min_adj` 的成员 → 只记缺口；`memory.low`
保护组照样被 LMKD 杀）、走查 CK（跨组 victim 顺序：`kill_heaviest=True` → [403, 402, 401]，False → [402, 403, 401]，
`min_adj` 边界 `adj == min_adj` 可杀、adj 0 的 top 不杀、`kill_timeout_ms=0` 允许同一步连杀 3 次）、
走查 CL（zram 满 → 整机 some 叠加压缩代价后被 LMKD 击杀、成员占用的 zram 压缩块随 `_kill` 释放、zram_used 归零）、
以及 `lmkd=None` 时旧口径逐字段不变（只记录 `under_min_kb`，`blocked_reason is None`、`kills == ()`）。

数值全部由 `memcg.py` + `memcg_global.py` + `lmkd.py` + `zram_compress.py` 的确定性规则手算，不依赖 pytest 以外任何库。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_global import (
    LMKD_UNDER_MIN_REASON,
    GlobalLinkConfig,
    GlobalLinkKill,
    LinkLmkdConfig,
    MemcgGlobalLink,
    validate_global_link_config,
)
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD
from sysperf.zram_compress import ZramCompressConfig


# ---------------------------------------------------------------------------
# 公共配置
# ---------------------------------------------------------------------------


def _zc(**overrides):
    """走查统一非线性 zram 配置：b=5.12、h=10.24、d=5.12、copy=0.512、some=4.0/ms。"""
    kwargs = dict(
        compress_ms_per_mb=5.12,
        incompressible_ms_per_mb=10.24,
        decompress_ms_per_mb=5.12,
        copy_ms_per_mb=0.512,
        some_per_compress_ms=4.0,
    )
    kwargs.update(overrides)
    return ZramCompressConfig(**kwargs)


# ---------------------------------------------------------------------------
# 配置字段与校验
# ---------------------------------------------------------------------------


def test_link_lmkd_config_fields_and_validation():
    lmkd = LinkLmkdConfig()
    assert (lmkd.min_adj, lmkd.kill_timeout_ms, lmkd.kill_heaviest) == (900, 1000, True)
    assert GlobalLinkConfig().lmkd is None
    assert LMKD_UNDER_MIN_REASON == "lmkd_under_min"
    assert GlobalLinkKill(0, "app", 1, "x", 900, 100).reason == "lmkd_under_min"

    cfg = GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(min_adj=600, kill_timeout_ms=0, kill_heaviest=False),
    )
    validate_global_link_config(cfg)
    assert cfg.lmkd is not None and cfg.lmkd.min_adj == 600

    # 加在字段表末尾：`zram_compress` 为止的旧位置参数仍兼容，`lmkd` 默认 None
    old = GlobalLinkConfig(200, 500, True, GlobalLinkConfig().psi, 4.0, 8.0, None)
    assert old.lmkd is None
    assert (old.min_kb, old.low_kb, old.protect_low) == (200, 500, True)
    assert (old.compress_ms_per_mb, old.swap_cost_some_per_mb, old.zram_compress) == (
        4.0,
        8.0,
        None,
    )

    # 边界合法值
    assert LinkLmkdConfig(min_adj=0).min_adj == 0
    assert LinkLmkdConfig(min_adj=1000).min_adj == 1000
    assert LinkLmkdConfig(kill_timeout_ms=0).kill_timeout_ms == 0

    for bad in (-1, 1001):
        with pytest.raises(ValueError, match=r"min_adj 必须在 \[0, 1000\] 之间"):
            LinkLmkdConfig(min_adj=bad)
    with pytest.raises(ValueError, match="kill_timeout_ms 不能为负"):
        LinkLmkdConfig(kill_timeout_ms=-1)
    with pytest.raises(ValueError, match="kill_heaviest 必须是 bool"):
        LinkLmkdConfig(kill_heaviest=1)

    # 经 GlobalLinkConfig / MemcgGlobalLink 构造期同样拦截
    with pytest.raises(ValueError, match=r"min_adj 必须在 \[0, 1000\] 之间"):
        GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=-1))
    with pytest.raises(ValueError, match="kill_timeout_ms 不能为负"):
        GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(kill_timeout_ms=-5))
    with pytest.raises(ValueError, match="kill_heaviest 必须是 bool"):
        MemcgGlobalLink(
            [MemcgGroupConfig("app")],
            [MemcgMember("a", 1, "app", 900, anon_kb=100, state=CACHED)],
            config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
            link=GlobalLinkConfig(
                min_kb=100, low_kb=200, lmkd=LinkLmkdConfig(kill_heaviest=0)
            ),
            free_kb=100,
        )


# ---------------------------------------------------------------------------
# 走查 CH：单步补不满 min → LMKD 杀到 min
# ---------------------------------------------------------------------------


def _ch_link():
    return MemcgGlobalLink(
        [MemcgGroupConfig("app")],
        [
            MemcgMember("app_cache", 101, "app", 500, anon_kb=200, state=CACHED),
            MemcgMember("app_bg", 102, "app", 700, anon_kb=300, state=CACHED),
        ],
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=600)
        ),
        free_kb=600,
    )


def test_walkthrough_ch_under_min_lmkd_kills_to_min():
    link = _ch_link()
    # charge app_bg(102) anon 500 → anon 800、free 600-500=100；组内无限额；整机 direct、zram 上限 0 补不动
    step = link.step([MemcgCharge(102, anon_kb=500)], 0)
    assert step.action == DIRECT_RECLAIM
    assert step.reclaimed_file_kb == 0 and step.swapped_kb == 0
    assert step.donor_groups == () and step.protected_groups == ()
    # app_bg 释放 800：free 100 → 900；some 15.0 → relieve ×0.4 = 6.0
    assert (step.free_kb, step.zram_used_kb) == (900, 0)
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (6.0, 0.0)
    assert step.under_min_kb == 0
    assert step.blocked_reason is None
    assert step.kills == (
        GlobalLinkKill(
            ts_ms=0,
            group="app",
            pid=102,
            name="app_bg",
            oom_score_adj=700,
            freed_kb=800,
            reason="lmkd_under_min",
        ),
    )
    # 组快照是整机回收 / LMKD 之前的时点；组内 OOM 口径不动
    assert step.groups[0].usage_kb == 1000 and step.groups[0].oom_killed is None
    assert link.sim.members[1].killed is True
    assert (
        link.sim.members[1].anon_kb,
        link.sim.members[1].file_kb,
        link.sim.members[1].zram_kb,
    ) == (0, 0, 0)
    assert link.sim.members[0].killed is False

    sm = link.summary()
    assert sm["free_kb"] == 900 and sm["zram_used_kb"] == 0
    assert sm["groups"]["app"]["usage_kb"] == 200
    assert sm["groups"]["app"]["killed_pids"] == []
    assert sm["under_min_steps"] == 0
    assert sm["global_direct_steps"] == 1
    assert sm["sys_psi_some_avg10"] == 6.0
    assert sm["sys_psi_full_avg10"] == 0.0
    assert sm["sys_psi_peak_some_avg10"] == 15.0
    assert sm["lmkd_kills"] == 1
    assert sm["lmkd_blocked_steps"] == 0
    assert sm["lmkd_blocked_reason_counts"] == {}
    assert sm["lmkd_killed_pids"] == [102]


# ---------------------------------------------------------------------------
# 走查 CI：冷却挡住第二步；ts 1000 再杀第二个补满 min
# ---------------------------------------------------------------------------


def _ci_link():
    return MemcgGlobalLink(
        [MemcgGroupConfig("app")],
        [
            MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
            MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
            MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
        ],
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=200,
            low_kb=500,
            lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000),
        ),
        free_kb=200,
    )


def test_walkthrough_ci_cooldown_blocks_then_next_step_kills():
    link = _ci_link()
    s1 = link.step([MemcgCharge(103, anon_kb=200)], 0)
    assert s1.action == DIRECT_RECLAIM
    assert s1.free_kb == 100 and s1.zram_used_kb == 0
    assert s1.kills == (
        GlobalLinkKill(
            ts_ms=0,
            group="app",
            pid=101,
            name="v1",
            oom_score_adj=900,
            freed_kb=100,
            reason="lmkd_under_min",
        ),
    )
    # 杀完 v1 后 free 100 仍 < 200，但距刚才的 kill 仅 0 ms < 1000 → 冷却挡住
    assert s1.blocked_reason == "kill_timeout"
    assert s1.under_min_kb == 100
    assert (s1.sys_psi_some_avg10, s1.sys_psi_full_avg10) == (6.0, 0.0)
    assert s1.groups[0].usage_kb == 400

    s2 = link.step([], 500)
    assert s2.action == DIRECT_RECLAIM
    assert s2.free_kb == 100 and s2.kills == ()
    assert s2.blocked_reason == "kill_timeout"
    assert s2.under_min_kb == 100
    # 没有 kill → 不 relieve：some 6.0 + 15.0 = 21.0；上一步 kill 已重置连续 direct → full 仍 0.0
    assert (s2.sys_psi_some_avg10, s2.sys_psi_full_avg10) == (21.0, 0.0)

    s3 = link.step([], 1000)
    assert s3.action == DIRECT_RECLAIM
    assert s3.free_kb == 200
    assert s3.kills == (
        GlobalLinkKill(
            ts_ms=1000,
            group="app",
            pid=102,
            name="v2",
            oom_score_adj=800,
            freed_kb=100,
            reason="lmkd_under_min",
        ),
    )
    assert s3.blocked_reason is None and s3.under_min_kb == 0
    # 步 3 observe 抬到 some 36.0 / full 12.0，击杀后 relieve ×0.4 → 14.4 / 4.8
    assert (s3.sys_psi_some_avg10, s3.sys_psi_full_avg10) == (14.4, 4.8)

    sm = link.summary()
    assert sm["global_direct_steps"] == 3
    assert sm["global_kswapd_steps"] == 0 and sm["global_ok_steps"] == 0
    # 步 1 杀 v1 后仍 100 < 200、步 2 仍 100 → 两步 under_min，步 3 才补满
    assert sm["under_min_steps"] == 2
    assert sm["lmkd_kills"] == 2
    assert sm["lmkd_blocked_steps"] == 2
    assert sm["lmkd_blocked_reason_counts"] == {"kill_timeout": 2}
    assert sm["lmkd_killed_pids"] == [101, 102]
    assert sm["free_kb"] == 200
    assert sm["sys_psi_some_avg10"] == 14.4 and sm["sys_psi_full_avg10"] == 4.8
    assert sm["sys_psi_peak_some_avg10"] == 36.0
    assert sm["sys_psi_peak_full_avg10"] == 12.0
    assert sm["groups"]["app"]["usage_kb"] == 200
    assert sm["groups"]["app"]["killed_pids"] == []
    assert link.last_lmkd_kill_ts_ms == 1000


# ---------------------------------------------------------------------------
# 走查 CJ：no_victim；memory.low 保护组照样被 LMKD 杀
# ---------------------------------------------------------------------------


def _cj_a_link(lmkd=LinkLmkdConfig(min_adj=900)):
    return MemcgGlobalLink(
        [MemcgGroupConfig("app")],
        [MemcgMember("app_cache", 101, "app", 500, anon_kb=200, state=CACHED)],
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=lmkd),
        free_kb=600,
    )


def test_walkthrough_cj_no_victim_and_protected_group_can_be_killed():
    # (a) 没有 adj >= 900 的存活成员 → no_victim，只记缺口、不动 PSI
    link = _cj_a_link()
    step = link.step([MemcgCharge(101, anon_kb=500)], 0)
    assert step.action == DIRECT_RECLAIM
    assert (step.free_kb, step.zram_used_kb) == (100, 0)
    assert step.kills == ()
    assert step.blocked_reason == "no_victim"
    assert step.under_min_kb == 100
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (15.0, 0.0)
    assert link.sim.members[0].killed is False
    sm = link.summary()
    assert sm["lmkd_kills"] == 0
    assert sm["lmkd_blocked_steps"] == 1
    assert sm["lmkd_blocked_reason_counts"] == {"no_victim": 1}
    assert sm["lmkd_killed_pids"] == []
    assert sm["under_min_steps"] == 1
    assert sm["groups"]["app"]["usage_kb"] == 700
    assert sm["free_kb"] == 100

    # (b) memory.low 保护组（usage 1000 <= low 1000）整机回收一页不动，但 LMKD 照样杀够格成员
    guarded = MemcgGlobalLink(
        [MemcgGroupConfig("bg", low_kb=1000)],
        [MemcgMember("bg_worker", 201, "bg", 900, anon_kb=900, state=CACHED)],
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=200, low_kb=500, protect_low=True, lmkd=LinkLmkdConfig(min_adj=900)
        ),
        free_kb=200,
    )
    step_b = guarded.step([MemcgCharge(201, anon_kb=100)], 0)
    assert step_b.action == DIRECT_RECLAIM
    assert step_b.protected_groups == ("bg",) and step_b.donor_groups == ()
    assert (step_b.reclaimed_file_kb, step_b.swapped_kb) == (0, 0)
    assert step_b.kills == (
        GlobalLinkKill(
            ts_ms=0,
            group="bg",
            pid=201,
            name="bg_worker",
            oom_score_adj=900,
            freed_kb=1000,
            reason="lmkd_under_min",
        ),
    )
    assert step_b.blocked_reason is None and step_b.under_min_kb == 0
    assert step_b.free_kb == 1100 and step_b.zram_used_kb == 0
    assert (step_b.sys_psi_some_avg10, step_b.sys_psi_full_avg10) == (6.0, 0.0)
    sm_b = guarded.summary()
    assert sm_b["lmkd_kills"] == 1 and sm_b["lmkd_killed_pids"] == [201]
    assert sm_b["groups"]["bg"]["usage_kb"] == 0
    assert sm_b["under_min_steps"] == 0


# ---------------------------------------------------------------------------
# 走查 CK：跨组 victim 选择 / kill_heaviest 分叉 / min_adj 边界 / 同步连杀
# ---------------------------------------------------------------------------


def _ck_link(kill_heaviest):
    return MemcgGlobalLink(
        [MemcgGroupConfig("bg"), MemcgGroupConfig("fg")],
        [
            MemcgMember("bg_a", 401, "bg", 800, anon_kb=100, state=CACHED),
            MemcgMember("fg_a", 402, "fg", 900, anon_kb=100, state=CACHED),
            MemcgMember("fg_b", 403, "fg", 900, anon_kb=300, state=CACHED),
            MemcgMember("fg_top", 404, "fg", 0, anon_kb=0, state=ACTIVE),
        ],
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=500,
            low_kb=800,
            lmkd=LinkLmkdConfig(
                min_adj=800, kill_timeout_ms=0, kill_heaviest=kill_heaviest
            ),
        ),
        free_kb=300,
    )


def test_walkthrough_ck_victim_choice_across_groups_and_tie_breaks():
    # kill_heaviest=True：同 adj(900) 先杀 rss 最大的 fg_b(300) → 再 fg_a(100) → 再 bg_a(adj==min_adj 800, 100)
    heavy = _ck_link(kill_heaviest=True)
    step_h = heavy.step([MemcgCharge(404, anon_kb=300)], 0)
    assert step_h.action == DIRECT_RECLAIM
    assert step_h.donor_groups == () and step_h.protected_groups == ()
    assert step_h.free_kb == 500
    assert step_h.blocked_reason is None and step_h.under_min_kb == 0
    assert [(k.pid, k.freed_kb, k.oom_score_adj) for k in step_h.kills] == [
        (403, 300, 900),
        (402, 100, 900),
        (401, 100, 800),
    ]
    assert all(k.reason == "lmkd_under_min" and k.ts_ms == 0 for k in step_h.kills)
    assert [k.group for k in step_h.kills] == ["fg", "fg", "bg"]
    # 三次击杀各 relieve 一次：15.0 → 6.0 → 2.4 → 0.96；full 始终 0.0
    assert (step_h.sys_psi_some_avg10, step_h.sys_psi_full_avg10) == (0.96, 0.0)
    assert step_h.groups[1].usage_kb == 700
    sm_h = heavy.summary()
    assert sm_h["lmkd_kills"] == 3
    assert sm_h["lmkd_killed_pids"] == [403, 402, 401]
    assert sm_h["lmkd_blocked_steps"] == 0 and sm_h["lmkd_blocked_reason_counts"] == {}
    assert sm_h["free_kb"] == 500 and sm_h["zram_used_kb"] == 0
    assert sm_h["groups"]["bg"]["usage_kb"] == 0
    assert sm_h["groups"]["fg"]["usage_kb"] == 300  # 只剩 ACTIVE 的 fg_top(adj 0 不够格)
    assert sm_h["groups"]["bg"]["killed_pids"] == []
    assert sm_h["groups"]["fg"]["killed_pids"] == []
    assert sm_h["under_min_steps"] == 0
    assert sm_h["global_direct_steps"] == 1
    assert sm_h["sys_psi_some_avg10"] == 0.96
    assert sm_h["sys_psi_peak_some_avg10"] == 15.0
    assert heavy.last_lmkd_kill_ts_ms == 0

    # kill_heaviest=False：同 adj(900) 取 pid 最小的 fg_a(402) → 再 fg_b(403) → 再 bg_a(401)
    light = _ck_link(kill_heaviest=False)
    step_l = light.step([MemcgCharge(404, anon_kb=300)], 0)
    assert step_l.free_kb == 500
    assert step_l.blocked_reason is None and step_l.under_min_kb == 0
    assert [(k.pid, k.freed_kb, k.oom_score_adj) for k in step_l.kills] == [
        (402, 100, 900),
        (403, 300, 900),
        (401, 100, 800),
    ]
    assert (step_l.sys_psi_some_avg10, step_l.sys_psi_full_avg10) == (0.96, 0.0)
    assert light.summary()["lmkd_killed_pids"] == [402, 403, 401]
    assert light.summary()["groups"]["fg"]["usage_kb"] == 300


# ---------------------------------------------------------------------------
# 走查 CL：zram 满 + 非线性压缩代价叠加后被 LMKD 击杀（压缩块随 _kill 释放）
# ---------------------------------------------------------------------------


def _cl_link():
    return MemcgGlobalLink(
        [MemcgGroupConfig("app", compressibility=0.5)],
        [MemcgMember("app_cache", 101, "app", 500, anon_kb=400, state=CACHED)],
        config=MemcgConfig(zram_limit_kb=100, compress_ratio=3.0),
        link=GlobalLinkConfig(
            min_kb=100,
            low_kb=500,
            zram_compress=_zc(),
            lmkd=LinkLmkdConfig(min_adj=400, kill_timeout_ms=1000),
        ),
        free_kb=600,
    )


def test_walkthrough_cl_lmkd_relieves_system_psi_and_zram_ledger():
    link = _cl_link()
    # 步 1（走查 BQ）：kswapd，换出 150 → free 350 / zram 100；非线性耗时 1.125 ms → some 2.0 + 4.5 = 6.5
    s1 = link.step([MemcgCharge(101, anon_kb=300)], 0)
    assert s1.action == KSWAPD
    assert s1.free_kb == 350 and s1.zram_used_kb == 100 and s1.swapped_kb == 150
    assert s1.donor_groups == ("app",) and s1.protected_groups == ()
    assert s1.compress_ms == 0.0 and s1.swap_cost_some == 0.0
    assert s1.zram_compress_ms == 1.125 and s1.zram_compress_cost_some == 4.5
    assert (s1.sys_psi_some_avg10, s1.sys_psi_full_avg10) == (6.5, 0.0)
    assert s1.kills == () and s1.blocked_reason is None and s1.under_min_kb == 0
    assert s1.groups[0].usage_kb == 700

    # 步 2：再 charge 300 → free 50 < min 100 → direct；zram 已满换出 0 → LMKD 杀 app_cache
    s2 = link.step([MemcgCharge(101, anon_kb=300)], 1000)
    assert s2.action == DIRECT_RECLAIM
    assert (s2.reclaimed_file_kb, s2.swapped_kb) == (0, 0)
    assert s2.donor_groups == ()
    # 击杀释放 anon 850 + zram 压缩块 100 = 950：free 50 → 1000、zram_used 100 → 0
    assert s2.kills == (
        GlobalLinkKill(
            ts_ms=1000,
            group="app",
            pid=101,
            name="app_cache",
            oom_score_adj=500,
            freed_kb=950,
            reason="lmkd_under_min",
        ),
    )
    assert (s2.free_kb, s2.zram_used_kb) == (1000, 0)
    assert s2.blocked_reason is None and s2.under_min_kb == 0
    # 步 2 observe 15.0 叠在 6.5 上 → 21.5，击杀后 relieve ×0.4 → 8.6
    assert (s2.sys_psi_some_avg10, s2.sys_psi_full_avg10) == (8.6, 0.0)
    victim = link.sim.members[0]
    assert victim.killed is True
    assert (victim.anon_kb, victim.zram_kb, victim.swapped_kb) == (0, 0, 0)

    sm = link.summary()
    assert sm["free_kb"] == 1000 and sm["zram_used_kb"] == 0 and sm["zram_peak_kb"] == 100
    assert sm["global_swapped_kb"] == 150
    assert sm["global_zram_compress_ms"] == 1.125
    assert sm["global_zram_compress_cost_some"] == 4.5
    assert sm["global_kswapd_steps"] == 1 and sm["global_direct_steps"] == 1
    assert sm["under_min_steps"] == 0
    assert sm["lmkd_kills"] == 1 and sm["lmkd_killed_pids"] == [101]
    assert sm["lmkd_blocked_steps"] == 0 and sm["lmkd_blocked_reason_counts"] == {}
    assert sm["sys_psi_some_avg10"] == 8.6
    assert sm["sys_psi_peak_some_avg10"] == 21.5
    assert sm["sys_psi_full_avg10"] == 0.0
    assert sm["groups"]["app"]["usage_kb"] == 0
    assert sm["groups"]["app"]["killed_pids"] == []
    assert sm["groups"]["app"]["swapped_kb"] == 0


# ---------------------------------------------------------------------------
# lmkd=None：旧口径逐字段不变
# ---------------------------------------------------------------------------


def test_lmkd_none_keeps_old_under_min_behavior():
    link = _cj_a_link(lmkd=None)
    step = link.step([MemcgCharge(101, anon_kb=500)], 0)
    assert step.action == DIRECT_RECLAIM
    assert step.free_kb == 100
    assert step.kills == ()
    assert step.blocked_reason is None
    assert step.under_min_kb == 100
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (15.0, 0.0)
    assert link.sim.members[0].killed is False
    sm = link.summary()
    assert sm["under_min_steps"] == 1
    assert sm["free_kb"] == 100 and sm["zram_used_kb"] == 0
    assert sm["lmkd_kills"] == 0
    assert sm["lmkd_blocked_steps"] == 0
    assert sm["lmkd_blocked_reason_counts"] == {}
    assert sm["lmkd_killed_pids"] == []
    assert link.last_lmkd_kill_ts_ms is None
