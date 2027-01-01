"""整机水位与 cgroup 限额联动层（`memcg_global.py`）测试（knowledge/04 第 4.8 节）。

覆盖：`MemcgGroupConfig.low_kb`（`memory.low`）字段与校验、`MemcgSimulator.group_names / group_config` 访问器、
`GlobalLinkConfig` / `validate_global_link_config` 校验、默认联动配置（0 / 0）与 `MemcgSimulator` 逐字段等价、
走查 AH（`memory.low` 保护 vs `protect_low=False`）、走查 AI（供体按未保护余量降序 + 文件页 → 匿名页两段阶梯）、
走查 AJ（整机 PSI：kswapd / 连续 direct 累 full / 补满 low 后 ok 衰减到 0）、走查 AK（组内 OOM kill 先把空闲拉回
low 以上 → 整机 ok）、走查 AL（zram 满 → `under_min_kb` 缺口）、走查 AM（组内 high 回收先结算、整机再补 gap）、
走查 AN（非整数压缩比 2.5 的原始页需求回退）、`_reclaim = _reclaim_files + _swap_out` 重构等价、确定性与 summary、
整机换出代价（`compress_ms_per_mb` / `swap_cost_some_per_mb`）：走查 AW（走查 AH 保护开 / 关：swapped 300 → 1.172 ms /
2.344 点 → 整机 some 4.344；swapped 399 → 1.559 / 3.117 → some 5.117）与走查 AX（走查 AJ 5 步累计 8.984 ms /
17.969 点 → some 53.969 / full 3.0、峰值 53.969 / 12.0）。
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
from sysperf.memcg_global import (
    GlobalLinkConfig,
    MemcgGlobalLink,
    validate_global_link_config,
)
from sysperf.psi_dynamics import PsiDynamicsConfig
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK


# ---------------------------------------------------------------------------
# 走查 AH 的公共场景：bg 受 memory.low 保护、fg 可回收（含一个 ACTIVE 成员）
# ---------------------------------------------------------------------------


def _ah_groups():
    return [
        MemcgGroupConfig("bg", low_kb=600),
        MemcgGroupConfig("fg"),
    ]


def _ah_members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def _ah_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _pool(sim):
    """台账不变量：free + Σ存活成员(anon + file) + zram_used 全程守恒。"""
    resident = sum(m.anon_kb + m.file_kb for m in sim.members if not m.killed)
    return sim.free_kb + resident + sim.zram_used_kb


# ---------------------------------------------------------------------------
# 配置 / 访问器 / 校验
# ---------------------------------------------------------------------------


def test_low_kb_field_and_group_accessors():
    g = MemcgGroupConfig("bg")
    assert (g.high_kb, g.max_kb, g.oom_group, g.low_kb) == (0, 0, False, 0)
    # low_kb 加在字段表末尾：旧位置参数 (name, high_kb, max_kb, oom_group) 仍兼容
    old = MemcgGroupConfig("bg", 100, 200, True)
    assert (old.high_kb, old.max_kb, old.oom_group, old.low_kb) == (100, 200, True, 0)
    assert MemcgGroupConfig("bg", low_kb=300).low_kb == 300
    with pytest.raises(ValueError, match="low_kb 不能为负"):
        MemcgGroupConfig("bg", low_kb=-1)

    sim = MemcgSimulator(
        [MemcgGroupConfig("bg", low_kb=300), MemcgGroupConfig("fg")],
        [MemcgMember("bg_w", 101, "bg", 900, anon_kb=200, state=CACHED)],
        free_kb=500,
    )
    assert sim.group_names == ("bg", "fg")
    assert sim.group_config("bg").low_kb == 300
    assert sim.group_config("fg").low_kb == 0
    with pytest.raises(KeyError, match="未知的组"):
        sim.group_config("nope")


def test_global_link_config_validation():
    cfg = GlobalLinkConfig()
    assert (cfg.min_kb, cfg.low_kb, cfg.protect_low) == (0, 0, True)
    assert isinstance(cfg.psi, PsiDynamicsConfig)
    assert GlobalLinkConfig(min_kb=200, low_kb=200).low_kb == 200
    validate_global_link_config(GlobalLinkConfig(min_kb=100, low_kb=300))
    with pytest.raises(ValueError, match="min_kb 不能为负"):
        GlobalLinkConfig(min_kb=-1)
    with pytest.raises(ValueError, match="low_kb 不能为负"):
        GlobalLinkConfig(low_kb=-1)
    with pytest.raises(ValueError, match="low_kb 不能小于 min_kb"):
        GlobalLinkConfig(min_kb=500, low_kb=400)
    with pytest.raises(ValueError, match="protect_low 必须是 bool"):
        GlobalLinkConfig(protect_low=1)

    # 构造联动层时校验：link 配置非法 → ValueError；整机 psi 配置非法 → PsiDynamics 报错；空组 → MemcgSimulator 报错
    groups = [MemcgGroupConfig("app")]
    with pytest.raises(ValueError, match="low_kb 不能小于 min_kb"):
        MemcgGlobalLink(
            groups,
            [MemcgMember("a", 1, "app", 900, anon_kb=100)],
            link=GlobalLinkConfig(min_kb=10, low_kb=5),
        )
    with pytest.raises(ValueError, match="decay_factor"):
        MemcgGlobalLink(
            groups,
            [MemcgMember("a", 1, "app", 900, anon_kb=100)],
            link=GlobalLinkConfig(psi=PsiDynamicsConfig(decay_factor=1.0)),
        )
    with pytest.raises(ValueError, match="groups 不能为空"):
        MemcgGlobalLink([], [], link=GlobalLinkConfig())


def test_link_default_config_is_sim_passthrough():
    """整机水位 0 / 0（默认）= 不启用整机联动：每一步与裸 `MemcgSimulator` 逐字段一致。"""
    link = MemcgGlobalLink(_ah_groups(), _ah_members(), config=_ah_config(), free_kb=800)
    plain = MemcgSimulator(_ah_groups(), _ah_members(), config=_ah_config(), free_kb=800)

    s1 = link.step([MemcgCharge(302, anon_kb=500)], 0)
    p1 = plain.step([MemcgCharge(302, anon_kb=500)], 0)
    assert s1.groups == p1.groups
    assert (s1.free_kb, s1.zram_used_kb) == (p1.free_kb, p1.zram_used_kb) == (300, 0)
    assert s1.ts_ms == 0
    assert s1.action == OK
    assert (s1.reclaimed_file_kb, s1.swapped_kb) == (0, 0)
    assert s1.donor_groups == ()
    assert s1.protected_groups == ()
    assert s1.under_min_kb == 0
    assert (s1.sys_psi_some_avg10, s1.sys_psi_full_avg10) == (0.0, 0.0)

    s2 = link.step([], 1_000)
    p2 = plain.step([], 1_000)
    assert s2.groups == p2.groups
    assert s2.action == OK

    plain_summary = plain.summary()
    link_summary = link.summary()
    for key, value in plain_summary.items():
        assert link_summary[key] == value
    assert link_summary["global_reclaimed_file_kb"] == 0
    assert link_summary["global_swapped_kb"] == 0
    assert link_summary["global_ok_steps"] == 2
    assert link_summary["global_kswapd_steps"] == 0
    assert link_summary["global_direct_steps"] == 0
    assert link_summary["global_donor_steps"] == {"bg": 0, "fg": 0}
    assert link_summary["under_min_steps"] == 0
    assert (link_summary["global_min_kb"], link_summary["global_low_kb"]) == (0, 0)
    assert link_summary["protect_low"] is True
    assert link_summary["sys_psi_some_avg10"] == 0.0
    assert link_summary["sys_psi_peak_some_avg10"] == 0.0


# ---------------------------------------------------------------------------
# 走查 AH：memory.low 保护 vs protect_low=False
# ---------------------------------------------------------------------------


def test_walkthrough_ah_memory_low_protection_skips_protected_group():
    """走查 AH（保护开）：bg usage 600 ≤ low 600 → 受保护不动；fg 换出 300 → free 450（补不满 low 500）。"""
    link = MemcgGlobalLink(
        _ah_groups(),
        _ah_members(),
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    step = link.step([MemcgCharge(302, anon_kb=500)], 0)
    assert step.action == KSWAPD
    assert (step.free_kb, step.zram_used_kb) == (450, 150)
    assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 300)
    assert step.donor_groups == ("fg",)
    assert step.protected_groups == ("bg",)
    assert step.under_min_kb == 0
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (2.0, 0.0)

    # 受保护的 bg 一页没动；fg 只换出可回收的 fg_cached 300，剩余预算落在 ACTIVE 的 fg_app 上换不出去
    bg_worker, fg_cached, fg_app = link.sim.members
    assert (bg_worker.anon_kb, bg_worker.swapped_kb, bg_worker.zram_kb) == (600, 0, 0)
    assert (fg_cached.anon_kb, fg_cached.swapped_kb, fg_cached.zram_kb) == (0, 300, 150)
    assert (fg_app.anon_kb, fg_app.swapped_kb) == (600, 0)
    assert link.sim.zram_peak_kb == 150

    # step.groups 是组内结算后、整机回收前的时点：fg usage 900、bg usage 600
    groups = {g.group: g for g in step.groups}
    assert [g.group for g in step.groups] == ["bg", "fg"]
    assert groups["fg"].usage_kb == 900
    assert groups["bg"].usage_kb == 600
    # 整机回收不推高组 PSI、不产生组内事件
    assert link.sim.group_psi("fg") == (0.0, 0.0)
    assert link.sim.group_psi("bg") == (0.0, 0.0)
    assert link.sim.events("bg") == {
        "low": 0,
        "high": 0,
        "max": 0,
        "oom": 0,
        "oom_kill": 0,
        "oom_group_kill": 0,
    }
    # 整机回收后的余量：bg 仍在保护线内（0），fg = 600（fg_cached 0 + fg_app 600）
    assert link.group_excess_kb("bg") == 0
    assert link.group_excess_kb("fg") == 600
    assert _pool(link.sim) == 800 + 600 + 300 + 100


def test_walkthrough_ah_without_protection_drains_bg():
    """走查 AH（保护关）：忽略 low_kb → 供体 fg 900、bg 600；fg 给 300 后 gap 50 由 bg 补 99 原始页 → free 500。"""
    link = MemcgGlobalLink(
        _ah_groups(),
        _ah_members(),
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500, protect_low=False),
        free_kb=800,
    )
    step = link.step([MemcgCharge(302, anon_kb=500)], 0)
    assert step.action == KSWAPD
    assert (step.free_kb, step.zram_used_kb) == (500, 199)
    assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 399)
    assert step.donor_groups == ("fg", "bg")
    assert step.protected_groups == ()
    assert step.under_min_kb == 0
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (2.0, 0.0)

    bg_worker, fg_cached, fg_app = link.sim.members
    assert (bg_worker.anon_kb, bg_worker.swapped_kb, bg_worker.zram_kb) == (501, 99, 49)
    assert (fg_cached.anon_kb, fg_cached.swapped_kb, fg_cached.zram_kb) == (0, 300, 150)
    assert (fg_app.anon_kb, fg_app.swapped_kb) == (600, 0)
    # protect_low=False → 余量 = usage（low 被忽略）
    assert link.group_excess_kb("bg") == 501
    assert link.group_excess_kb("fg") == 600
    assert link.sim.zram_peak_kb == 199
    assert _pool(link.sim) == 800 + 600 + 300 + 100


# ---------------------------------------------------------------------------
# 走查 AI：供体按未保护余量降序 + 文件页 → 匿名页两段阶梯
# ---------------------------------------------------------------------------


def _ai_groups():
    # 配置顺序 alpha → beta → gamma，与「未保护余量降序」正好相反（gamma 700 > beta 500 > alpha 200）
    return [MemcgGroupConfig("alpha"), MemcgGroupConfig("beta"), MemcgGroupConfig("gamma")]


def _ai_members():
    return [
        MemcgMember("alpha_cache", 301, "alpha", 100, anon_kb=100, file_kb=100, state=CACHED),
        MemcgMember("beta_cache", 201, "beta", 800, anon_kb=400, file_kb=100, state=CACHED),
        MemcgMember("gamma_big", 101, "gamma", 300, anon_kb=300, state=CACHED),
    ]


def test_walkthrough_ai_file_then_anon_ladder_and_donor_order():
    link = MemcgGlobalLink(
        _ai_groups(),
        _ai_members(),
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=600),
        free_kb=700,
    )
    step = link.step([MemcgCharge(101, anon_kb=400)], 0)
    assert step.action == KSWAPD
    # 余量降序：gamma(700) → beta(500) → alpha(200)；阶梯一从 beta 收 100、alpha 收 100 → free 500；
    # 阶梯二 gamma 需 ceil(100×2) 回退到 199 原始页（净 199 − 99 = 100）→ free 600
    assert (step.reclaimed_file_kb, step.swapped_kb) == (200, 199)
    assert step.donor_groups == ("beta", "alpha", "gamma")
    assert step.protected_groups == ()
    assert (step.free_kb, step.zram_used_kb) == (600, 99)
    assert step.under_min_kb == 0
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (2.0, 0.0)

    alpha_cache, beta_cache, gamma_big = link.sim.members
    assert (alpha_cache.anon_kb, alpha_cache.file_kb) == (100, 0)
    assert (beta_cache.anon_kb, beta_cache.file_kb) == (400, 0)
    assert (gamma_big.anon_kb, gamma_big.swapped_kb, gamma_big.zram_kb) == (501, 199, 99)
    assert link.sim.zram_peak_kb == 99
    assert _pool(link.sim) == 700 + 200 + 500 + 300
    # 整机回收后余量：alpha 100（file 清零）、beta 400、gamma 501
    assert link.group_excess_kb("alpha") == 100
    assert link.group_excess_kb("beta") == 400
    assert link.group_excess_kb("gamma") == 501


# ---------------------------------------------------------------------------
# 走查 AJ：整机 PSI（kswapd / 连续 direct 累 full / 补满 low 后 ok 衰减到 0）
# ---------------------------------------------------------------------------


def _psi_groups():
    return [MemcgGroupConfig("app")]


def _psi_members():
    return [MemcgMember("app_cache", 101, "app", 500, anon_kb=1_000, state=CACHED)]


def test_walkthrough_aj_system_psi_direct_full_and_kswapd_decay():
    link = MemcgGlobalLink(
        _psi_groups(),
        _psi_members(),
        config=MemcgConfig(zram_limit_kb=5_000, compress_ratio=2.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=600,
    )
    s1 = link.step([MemcgCharge(101, anon_kb=400)], 0)
    assert (s1.action, s1.free_kb, s1.swapped_kb, s1.zram_used_kb) == (KSWAPD, 500, 599, 299)
    assert (s1.sys_psi_some_avg10, s1.sys_psi_full_avg10) == (2.0, 0.0)

    s2 = link.step([MemcgCharge(101, anon_kb=400)], 1_000)
    assert (s2.action, s2.free_kb, s2.swapped_kb, s2.zram_used_kb) == (
        DIRECT_RECLAIM,
        500,
        799,
        698,
    )
    # 第 1 次 direct：some +15，full 还没开始累（要连续 full_after_consecutive_direct=2 步）
    assert (s2.sys_psi_some_avg10, s2.sys_psi_full_avg10) == (17.0, 0.0)

    s3 = link.step([MemcgCharge(101, anon_kb=400)], 2_000)
    assert (s3.action, s3.free_kb, s3.swapped_kb, s3.zram_used_kb) == (
        DIRECT_RECLAIM,
        500,
        799,
        1_097,
    )
    # 连续第 2 步 direct：some 17 → 32，full 0 → 12
    assert (s3.sys_psi_some_avg10, s3.sys_psi_full_avg10) == (32.0, 12.0)

    s4 = link.step([MemcgCharge(101, anon_kb=100)], 3_000)
    # 余量只剩 103 < 需求 199：换出 103（净 52）→ free 452（补不满 low 500），kswapd 只 +some，full 衰减 0.5
    assert (s4.action, s4.free_kb, s4.swapped_kb, s4.zram_used_kb) == (
        KSWAPD,
        452,
        103,
        1_148,
    )
    assert (s4.sys_psi_some_avg10, s4.sys_psi_full_avg10) == (34.0, 6.0)
    assert s4.donor_groups == ("app",)

    s5 = link.step([], 4_000)
    # 该组已无可回收页（anon 0）：仍判 kswapd、不动账本，只推进整机 PSI
    assert (s5.action, s5.free_kb, s5.swapped_kb, s5.zram_used_kb) == (KSWAPD, 452, 0, 1_148)
    assert s5.donor_groups == ()
    assert (s5.sys_psi_some_avg10, s5.sys_psi_full_avg10) == (36.0, 3.0)

    app_cache = link.sim.members[0]
    assert (app_cache.anon_kb, app_cache.swapped_kb, app_cache.zram_kb) == (0, 2_300, 1_148)
    assert link.sim.zram_peak_kb == 1_148
    assert _pool(link.sim) == 600 + 1_000

    summary = link.summary()
    assert summary["steps"] == 5
    assert summary["global_swapped_kb"] == 599 + 799 + 799 + 103
    assert summary["global_reclaimed_file_kb"] == 0
    assert (summary["global_kswapd_steps"], summary["global_direct_steps"]) == (3, 2)
    assert summary["global_ok_steps"] == 0
    assert summary["global_donor_steps"] == {"app": 4}
    assert summary["under_min_steps"] == 0
    assert summary["sys_psi_some_avg10"] == 36.0
    assert summary["sys_psi_full_avg10"] == 3.0
    assert summary["sys_psi_peak_some_avg10"] == 36.0
    assert summary["sys_psi_peak_full_avg10"] == 12.0


def test_sys_psi_ok_decay_after_global_reclaim_reaches_low():
    link = MemcgGlobalLink(
        _psi_groups(),
        _psi_members(),
        config=MemcgConfig(zram_limit_kb=5_000, compress_ratio=2.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=600,
    )
    first = link.step([MemcgCharge(101, anon_kb=400)], 0)
    assert (first.action, first.free_kb) == (KSWAPD, 500)
    assert first.sys_psi_some_avg10 == 2.0
    # free 恰好补到 low 500 → 之后空步都是整机 ok：some 2.0 → 1.0 → 0.5 → 0.25 → 0.125 → 0.062 → 0.0
    # （`PsiDynamics._scale` 每次都 round(…, 3)：round(0.0625, 3) = 0.062；再下一步 0.031 < min_reported 0.05 → 0.0）
    somes = []
    for i in range(1, 7):
        step = link.step([], i * 1_000)
        assert step.action == OK
        assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 0)
        assert step.donor_groups == () and step.protected_groups == ()
        somes.append(step.sys_psi_some_avg10)
        assert step.sys_psi_full_avg10 == 0.0
    assert somes == [1.0, 0.5, 0.25, 0.125, 0.062, 0.0]
    assert link.summary()["global_ok_steps"] == 6
    assert link.summary()["sys_psi_peak_some_avg10"] == 2.0


# ---------------------------------------------------------------------------
# 走查 AK：组内 OOM kill 先把空闲拉回 low 以上 → 整机 ok
# ---------------------------------------------------------------------------


def test_walkthrough_ak_group_oom_kill_clears_global_pressure():
    link = MemcgGlobalLink(
        [MemcgGroupConfig("app", max_kb=1_000)],
        [
            MemcgMember("app_cache", 101, "app", 500, anon_kb=600, state=CACHED),
            MemcgMember("app_hog", 102, "app", 950, anon_kb=300, state=CACHED),
        ],
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=900,
    )
    step = link.step([MemcgCharge(102, anon_kb=200)], 0)
    # 组内结算：app usage 1 100 > max 1 000 → 组内回收（zram 0 换不出去）→ 组内 OOM 杀 app_hog（adj 950）释放 500
    app_group = step.groups[0]
    assert app_group.group == "app"
    assert app_group.max_hit is True
    assert app_group.oom_killed is not None
    assert app_group.oom_killed.pid == 102
    assert app_group.oom_killed.freed_kb == 500
    assert app_group.usage_kb == 600
    # 组 PSI：max 回收记 direct（some 15.0）→ kill 后 relieve ×0.4 = 6.0
    assert (app_group.psi_some_avg10, app_group.psi_full_avg10) == (6.0, 0.0)
    # 整机：free 900 − 200 + 500 = 1 200 ≥ low 500 → ok，不做整机回收，整机 PSI 不被组内 OOM 推高
    assert step.action == OK
    assert (step.free_kb, step.zram_used_kb) == (1_200, 0)
    assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 0)
    assert step.donor_groups == ()
    assert step.protected_groups == ()
    assert step.under_min_kb == 0
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (0.0, 0.0)

    app_cache, app_hog = link.sim.members
    assert (app_hog.killed, app_hog.anon_kb) == (True, 0)
    assert (app_cache.anon_kb, app_cache.file_kb) == (600, 0)
    assert _pool(link.sim) == 900 + 900
    summary = link.summary()
    assert summary["groups"]["app"]["oom_kills"] == 1
    assert summary["groups"]["app"]["psi_some_avg10"] == 6.0
    assert summary["global_ok_steps"] == 1
    assert summary["sys_psi_some_avg10"] == 0.0


# ---------------------------------------------------------------------------
# 走查 AL：共享 zram 满 → 换不出去 → under_min_kb 缺口 + 连续 direct 累 full
# ---------------------------------------------------------------------------


def test_walkthrough_al_under_min_when_shared_zram_full():
    link = MemcgGlobalLink(
        _psi_groups(),
        _psi_members(),
        config=MemcgConfig(zram_limit_kb=100, compress_ratio=2.0),
        link=GlobalLinkConfig(min_kb=300, low_kb=500),
        free_kb=400,
    )
    s1 = link.step([MemcgCharge(101, anon_kb=300)], 0)
    # free 100 < min 300 → direct；需求 799 原始页，但 zram 只剩 100 kB → orig_capacity 200 → 只能换出 200（cost 100）
    assert s1.action == DIRECT_RECLAIM
    assert (s1.free_kb, s1.zram_used_kb) == (200, 100)
    assert (s1.reclaimed_file_kb, s1.swapped_kb) == (0, 200)
    assert s1.donor_groups == ("app",)
    assert s1.under_min_kb == 100
    assert (s1.sys_psi_some_avg10, s1.sys_psi_full_avg10) == (15.0, 0.0)
    app_cache = link.sim.members[0]
    assert (app_cache.anon_kb, app_cache.swapped_kb, app_cache.zram_kb) == (1_100, 200, 100)

    s2 = link.step([], 1_000)
    # zram 已满（zram_free 0）→ 一点都换不出去，缺口仍在；连续第 2 步 direct → full 开始累
    assert s2.action == DIRECT_RECLAIM
    assert (s2.free_kb, s2.zram_used_kb) == (200, 100)
    assert (s2.reclaimed_file_kb, s2.swapped_kb) == (0, 0)
    assert s2.donor_groups == ()
    assert s2.under_min_kb == 100
    assert (s2.sys_psi_some_avg10, s2.sys_psi_full_avg10) == (30.0, 12.0)
    assert _pool(link.sim) == 400 + 1_000

    summary = link.summary()
    assert summary["under_min_steps"] == 2
    assert summary["global_direct_steps"] == 2
    assert summary["global_swapped_kb"] == 200
    assert summary["global_donor_steps"] == {"app": 1}
    assert summary["zram_peak_kb"] == 100
    assert summary["sys_psi_peak_full_avg10"] == 12.0


# ---------------------------------------------------------------------------
# 走查 AM：组内 high 回收先结算，整机水位仍不足时整机再补 gap
# ---------------------------------------------------------------------------


def test_walkthrough_am_group_high_reclaim_first_then_global_topup():
    link = MemcgGlobalLink(
        [MemcgGroupConfig("bg", high_kb=500), MemcgGroupConfig("fg")],
        [
            MemcgMember("bg_worker", 201, "bg", 900, anon_kb=800, state=CACHED),
            MemcgMember("fg_cache", 301, "fg", 400, anon_kb=500, state=CACHED),
        ],
        config=MemcgConfig(zram_limit_kb=2_000, compress_ratio=2.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=600),
        free_kb=800,
    )
    step = link.step(
        [MemcgCharge(201, anon_kb=500), MemcgCharge(301, anon_kb=200)], 0
    )
    # 1) 组内结算：bg 1 300 > high 500 → 组内换出 800（zram 400）→ bg 500、free 500
    groups = {g.group: g for g in step.groups}
    assert groups["bg"].high_hit is True
    assert groups["bg"].usage_kb == 500
    assert groups["bg"].swapped_kb == 800
    assert groups["bg"].psi_some_avg10 == 15.0
    assert groups["fg"].usage_kb == 700
    assert groups["fg"].swapped_kb == 0
    assert groups["fg"].psi_some_avg10 == 0.0
    # 2) 整机：free 500 < low 600 → kswapd；供体余量 fg 700 > bg 500 → fg 换出 199（净 100）→ free 600
    assert step.action == KSWAPD
    assert (step.free_kb, step.zram_used_kb) == (600, 499)
    assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 199)
    assert step.donor_groups == ("fg",)
    assert step.protected_groups == ()
    assert step.under_min_kb == 0
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (2.0, 0.0)

    bg_worker, fg_cache = link.sim.members
    assert (bg_worker.anon_kb, bg_worker.swapped_kb, bg_worker.zram_kb) == (500, 800, 400)
    assert (fg_cache.anon_kb, fg_cache.swapped_kb, fg_cache.zram_kb) == (501, 199, 99)
    assert _pool(link.sim) == 800 + 800 + 500

    summary = link.summary()
    assert summary["zram_peak_kb"] == 499
    assert summary["global_swapped_kb"] == 199
    assert summary["groups"]["bg"]["swapped_kb"] == 800
    assert summary["groups"]["bg"]["high_events"] == 1
    assert summary["groups"]["fg"]["swapped_kb"] == 0
    assert summary["global_donor_steps"] == {"bg": 0, "fg": 1}


# ---------------------------------------------------------------------------
# 走查 AN：非整数压缩比 2.5 的原始页需求回退
# ---------------------------------------------------------------------------


def test_walkthrough_an_non_integer_ratio_steps_back_to_minimal_x():
    link = MemcgGlobalLink(
        _psi_groups(),
        _psi_members(),
        config=MemcgConfig(zram_limit_kb=2_000, compress_ratio=2.5),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=500,
    )
    step = link.step([MemcgCharge(101, anon_kb=300)], 0)
    # gap 300 → ceil(300×2.5/1.5) = 500，但净收益 499 − int(499/2.5=199.6→199) = 300 已够 → 回退到 499
    assert step.action == KSWAPD
    assert step.swapped_kb == 499
    assert step.zram_used_kb == 199
    assert step.free_kb == 500
    app_cache = link.sim.members[0]
    assert (app_cache.anon_kb, app_cache.swapped_kb, app_cache.zram_kb) == (801, 499, 199)
    assert _pool(link.sim) == 500 + 1_000


# ---------------------------------------------------------------------------
# 7.21 重构护栏：_reclaim = _reclaim_files + _swap_out
# ---------------------------------------------------------------------------


def test_reclaim_is_reclaim_files_plus_swap_out():
    groups = [MemcgGroupConfig("g")]
    cfg = MemcgConfig(zram_limit_kb=100, compress_ratio=2.0)
    sim_a = MemcgSimulator(
        groups,
        [MemcgMember("a", 1, "g", 900, anon_kb=400, file_kb=300, state=CACHED)],
        config=cfg,
        free_kb=100,
    )
    sim_b = MemcgSimulator(
        groups,
        [MemcgMember("a", 1, "g", 900, anon_kb=400, file_kb=300, state=CACHED)],
        config=cfg,
        free_kb=100,
    )
    f, s = sim_a._reclaim("g", 500)
    fb = sim_b._reclaim_files("g", 500)
    sb = sim_b._swap_out("g", 500 - fb)
    assert (fb, sb) == (f, s) == (300, 200)
    assert (sim_a.free_kb, sim_a.zram_used_kb) == (sim_b.free_kb, sim_b.zram_used_kb) == (500, 100)
    m_a, m_b = sim_a.members[0], sim_b.members[0]
    assert (m_a.anon_kb, m_a.file_kb, m_a.swapped_kb, m_a.zram_kb) == (
        m_b.anon_kb,
        m_b.file_kb,
        m_b.swapped_kb,
        m_b.zram_kb,
    ) == (200, 0, 200, 100)
    assert sim_a._reclaim("g", 0) == (0, 0)
    assert sim_a._reclaim("g", -5) == (0, 0)


# ---------------------------------------------------------------------------
# 确定性与多步 run
# ---------------------------------------------------------------------------


def test_link_run_determinism_and_summary():
    steps = [(0, [MemcgCharge(302, anon_kb=500)]), (1_000, [])]

    def _run():
        link = MemcgGlobalLink(
            _ah_groups(),
            _ah_members(),
            config=_ah_config(),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=800,
        )
        return link, link.run(steps)

    link_a, out_a = _run()
    link_b, out_b = _run()
    assert out_a == out_b
    assert len(out_a) == 2
    assert len(link_a.history) == 2
    assert len(link_a.sim.history) == 2
    assert [s.action for s in out_a] == [KSWAPD, KSWAPD]
    # 第二步：free 450 仍 < low 500 → 再判 kswapd，但 fg 只剩 ACTIVE 的 fg_app / bg 受保护 → 一点都回收不到
    second = out_a[1]
    assert (second.free_kb, second.swapped_kb) == (450, 0)
    assert second.donor_groups == ()
    assert second.protected_groups == ("bg",)
    assert (second.sys_psi_some_avg10, second.sys_psi_full_avg10) == (4.0, 0.0)

    summary = link_a.summary()
    assert summary["steps"] == 2
    assert (summary["free_kb"], summary["zram_used_kb"], summary["zram_peak_kb"]) == (450, 150, 150)
    assert summary["global_swapped_kb"] == 300
    assert summary["global_reclaimed_file_kb"] == 0
    assert (summary["global_kswapd_steps"], summary["global_ok_steps"]) == (2, 0)
    assert summary["global_direct_steps"] == 0
    assert summary["global_donor_steps"] == {"bg": 0, "fg": 1}
    assert summary["under_min_steps"] == 0
    assert summary["sys_psi_some_avg10"] == 4.0
    assert summary["sys_psi_peak_some_avg10"] == 4.0
    assert summary["sys_psi_full_avg10"] == 0.0
    assert summary["sys_psi_peak_full_avg10"] == 0.0
    assert summary["groups"]["fg"]["psi_peak_some_avg10"] == 0.0
    assert link_a.watermarks == {"min": 200, "low": 500}


# ---------------------------------------------------------------------------
# 整机换出代价（knowledge/04 4.10）：compress_ms_per_mb / swap_cost_some_per_mb
# ---------------------------------------------------------------------------


def test_global_link_cost_config_and_swap_cost_helpers():
    cfg = GlobalLinkConfig()
    assert (cfg.compress_ms_per_mb, cfg.swap_cost_some_per_mb) == (0.0, 0.0)
    assert (cfg.compress_ms(300), cfg.swap_cost_some(300)) == (0.0, 0.0)
    # 系数加在字段表末尾：旧位置参数 (min_kb, low_kb, protect_low, psi) 仍兼容
    old = GlobalLinkConfig(200, 500, False, PsiDynamicsConfig())
    assert (old.min_kb, old.low_kb, old.protect_low) == (200, 500, False)
    assert (old.compress_ms_per_mb, old.swap_cost_some_per_mb) == (0.0, 0.0)

    cost = GlobalLinkConfig(compress_ms_per_mb=4.0, swap_cost_some_per_mb=8.0)
    # round(kb × 系数 / 1024, 3)：300 → 1.172 / 2.344，199 → 0.777 / 1.555，399 → 1.559 / 3.117
    assert (cost.compress_ms(300), cost.compress_ms(199), cost.compress_ms(399)) == (
        1.172,
        0.777,
        1.559,
    )
    assert (
        cost.swap_cost_some(300),
        cost.swap_cost_some(199),
        cost.swap_cost_some(399),
    ) == (2.344, 1.555, 3.117)
    # 0 / 负值不折算
    assert (
        cost.compress_ms(0),
        cost.compress_ms(-5),
        cost.swap_cost_some(0),
        cost.swap_cost_some(-5),
    ) == (0.0, 0.0, 0.0, 0.0)

    for bad in (-1, -0.5, float("nan")):
        with pytest.raises(ValueError, match="compress_ms_per_mb 不能为负"):
            GlobalLinkConfig(compress_ms_per_mb=bad)
        with pytest.raises(ValueError, match="swap_cost_some_per_mb 不能为负"):
            GlobalLinkConfig(swap_cost_some_per_mb=bad)

    # 构造联动层时校验：负系数 → ValueError
    with pytest.raises(ValueError, match="compress_ms_per_mb 不能为负"):
        MemcgGlobalLink(
            _ah_groups(),
            _ah_members(),
            config=_ah_config(),
            link=GlobalLinkConfig(min_kb=200, low_kb=500, compress_ms_per_mb=-1.0),
            free_kb=800,
        )


def test_walkthrough_aw_global_swap_cost_feeds_system_psi():
    """走查 AW：走查 AH + 整机换出代价（compress_ms_per_mb=4.0 / swap_cost_some_per_mb=8.0）。"""

    def _run(protect_low):
        link = MemcgGlobalLink(
            _ah_groups(),
            _ah_members(),
            config=_ah_config(),
            link=GlobalLinkConfig(
                min_kb=200,
                low_kb=500,
                protect_low=protect_low,
                compress_ms_per_mb=4.0,
                swap_cost_some_per_mb=8.0,
            ),
            free_kb=800,
        )
        step = link.step([MemcgCharge(302, anon_kb=500)], 0)
        return link, step

    # 保护开：swapped 300 → 压缩 1.172 ms、some 代价 2.344 点；observe(kswapd)=2.0 后 add_some → 4.344
    link_on, s_on = _run(True)
    assert (s_on.action, s_on.swapped_kb, s_on.free_kb, s_on.zram_used_kb) == (
        KSWAPD,
        300,
        450,
        150,
    )
    assert (s_on.compress_ms, s_on.swap_cost_some) == (1.172, 2.344)
    assert (s_on.sys_psi_some_avg10, s_on.sys_psi_full_avg10) == (4.344, 0.0)
    summary_on = link_on.summary()
    assert summary_on["global_swapped_kb"] == 300
    assert summary_on["global_compress_ms"] == 1.172
    assert summary_on["global_swap_cost_some"] == 2.344
    assert summary_on["global_compress_ms_per_mb"] == 4.0
    assert summary_on["global_swap_cost_some_per_mb"] == 8.0
    assert summary_on["sys_psi_some_avg10"] == 4.344
    assert summary_on["sys_psi_peak_some_avg10"] == 4.344
    assert summary_on["sys_psi_full_avg10"] == 0.0
    assert summary_on["sys_psi_peak_full_avg10"] == 0.0
    # 整机换出代价只记整机账：组内 compress_ms / 组 PSI 仍 0.0
    assert summary_on["groups"]["fg"]["compress_ms"] == 0.0
    assert summary_on["groups"]["fg"]["psi_some_avg10"] == 0.0
    assert summary_on["groups"]["bg"]["psi_some_avg10"] == 0.0

    # 保护关：swapped 399 → 压缩 1.559 ms、some 代价 3.117 点 → 整机 some 2.0 + 3.117 = 5.117
    link_off, s_off = _run(False)
    assert (s_off.action, s_off.swapped_kb, s_off.free_kb, s_off.zram_used_kb) == (
        KSWAPD,
        399,
        500,
        199,
    )
    assert (s_off.compress_ms, s_off.swap_cost_some) == (1.559, 3.117)
    assert (s_off.sys_psi_some_avg10, s_off.sys_psi_full_avg10) == (5.117, 0.0)
    summary_off = link_off.summary()
    assert (
        summary_off["global_compress_ms"],
        summary_off["global_swap_cost_some"],
    ) == (1.559, 3.117)
    assert summary_off["sys_psi_peak_some_avg10"] == 5.117

    # 系数 0.0（默认）= 不计代价：整机 some 回到 2.0，summary 新键为 0.0
    link_zero = MemcgGlobalLink(
        _ah_groups(),
        _ah_members(),
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    sz = link_zero.step([MemcgCharge(302, anon_kb=500)], 0)
    assert (sz.compress_ms, sz.swap_cost_some) == (0.0, 0.0)
    assert (sz.sys_psi_some_avg10, sz.sys_psi_full_avg10) == (2.0, 0.0)
    zs = link_zero.summary()
    assert (zs["global_compress_ms"], zs["global_swap_cost_some"]) == (0.0, 0.0)
    assert (zs["global_compress_ms_per_mb"], zs["global_swap_cost_some_per_mb"]) == (
        0.0,
        0.0,
    )


def test_walkthrough_ax_cost_accumulates_over_aj_steps():
    """走查 AX：走查 AJ 5 步 + 换出代价系数 → 逐步代价 / 整机 PSI 序列与累计。"""
    link = MemcgGlobalLink(
        _psi_groups(),
        _psi_members(),
        config=MemcgConfig(zram_limit_kb=5_000, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=200,
            low_kb=500,
            compress_ms_per_mb=4.0,
            swap_cost_some_per_mb=8.0,
        ),
        free_kb=600,
    )
    out = link.run(
        [
            (0, [MemcgCharge(101, anon_kb=400)]),
            (1_000, [MemcgCharge(101, anon_kb=400)]),
            (2_000, [MemcgCharge(101, anon_kb=400)]),
            (3_000, [MemcgCharge(101, anon_kb=100)]),
            (4_000, []),
        ]
    )
    # 换出量与走查 AJ 相同：代价只记账 + 叠加整机 some，不改回收决策
    assert [s.swapped_kb for s in out] == [599, 799, 799, 103, 0]
    assert [s.action for s in out] == [
        KSWAPD,
        DIRECT_RECLAIM,
        DIRECT_RECLAIM,
        KSWAPD,
        KSWAPD,
    ]
    assert [s.compress_ms for s in out] == [2.34, 3.121, 3.121, 0.402, 0.0]
    assert [s.swap_cost_some for s in out] == [4.68, 6.242, 6.242, 0.805, 0.0]
    # some：kswapd 2.0 + 4.68 = 6.68；direct 21.68 + 6.242 = 27.922；42.922 + 6.242 = 49.164；
    # kswapd 51.164 + 0.805 = 51.969；kswapd 53.969 + 0.0
    assert [s.sys_psi_some_avg10 for s in out] == [6.68, 27.922, 49.164, 51.969, 53.969]
    assert [s.sys_psi_full_avg10 for s in out] == [0.0, 0.0, 12.0, 6.0, 3.0]

    summary = link.summary()
    assert summary["global_swapped_kb"] == 2_300
    assert summary["global_compress_ms"] == 8.984
    assert summary["global_swap_cost_some"] == 17.969
    assert summary["sys_psi_some_avg10"] == 53.969
    assert summary["sys_psi_full_avg10"] == 3.0
    assert summary["sys_psi_peak_some_avg10"] == 53.969
    assert summary["sys_psi_peak_full_avg10"] == 12.0
    assert summary["groups"]["app"]["compress_ms"] == 0.0
    assert summary["groups"]["app"]["psi_some_avg10"] == 0.0
