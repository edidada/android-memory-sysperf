"""整机联动层的组可压缩性 × 非线性 zram 压缩 × 压缩 CPU → 整机 some 反馈（knowledge/04 第 4.11 节，7.26）。

覆盖：`MemcgGroupConfig.compressibility`（c ∈ (0, 1]，默认 1.0、旧位置参数兼容、非法值报错）与
`GlobalLinkConfig.zram_compress`（默认 None = 不启用、非法 order / 负系数 / NaN 构造即报错）、
`MemcgSimulator._swap_out(..., ratio=...)` 的临时压缩比、走查 BN（单组 c=0.5 vs c=1.0 vs 不配 zram 的对照）、
走查 BO（两组不同 c：alpha 1.0 / beta 0.5，含无 zram 对照）、走查 BP（线性代价 + 非线性 zram 代价叠加 + ok 步衰减）、
走查 BQ（zram 上限饱和 → `under_min_kb` 缺口）、走查 BR（组内 high 回收不看 compressibility、不走非线性账本）、
走查 BS（`memcg_global_cost_benefit` 行指标 + `flatten` / `run_memcg_global_grid` 两新键）、
走查 BT（`low_kb=500` + `protect_low=False`：fg 只能换 300、缺口递补给 bg（c=1.0）再换 149，一步内混合两种压缩比
2.25 + 0.745 = 2.995 ms，4 点扫描行顺序 [298, 298, 300, 449]）、
`some_per_compress_ms=0` 不叠加不刷峰、`zram_compress=None` 时 `compressibility` 被忽略。

数值全部由 `memcg.py` + `memcg_global.py` + `zram_compress.py` 的确定性规则手算，不依赖 pytest 以外任何库。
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
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan
from sysperf.memcg_global_whatif import run_memcg_global_grid
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK
from sysperf.zram_compress import ZramCompressConfig


# ---------------------------------------------------------------------------
# 公共场景与配置
# ---------------------------------------------------------------------------


def _zc(**overrides):
    """走查统一的非线性 zram 配置：b=5.12、h=10.24、d=5.12、k=0.512、some=4.0/ms。"""
    kwargs = dict(
        compress_ms_per_mb=5.12,
        incompressible_ms_per_mb=10.24,
        decompress_ms_per_mb=5.12,
        copy_ms_per_mb=0.512,
        some_per_compress_ms=4.0,
    )
    kwargs.update(overrides)
    return ZramCompressConfig(**kwargs)


# 走查 BN / BS 场景：复用 AH 的 bg（memory.low 600 保护）/ fg（c = 0.5）两组三成员
def _bn_groups():
    return [
        MemcgGroupConfig("bg", low_kb=600),
        MemcgGroupConfig("fg", compressibility=0.5),
    ]


def _bn_members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def _bn_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0)


# ---------------------------------------------------------------------------
# 配置字段与校验
# ---------------------------------------------------------------------------


def test_group_compressibility_field_and_validation():
    g = MemcgGroupConfig("app")
    assert g.compressibility == 1.0
    # 加在字段表末尾：旧位置参数 (name, high_kb, max_kb, oom_group, low_kb) 仍兼容
    old = MemcgGroupConfig("app", 100, 200, True, 300)
    assert (old.high_kb, old.max_kb, old.oom_group, old.low_kb, old.compressibility) == (
        100,
        200,
        True,
        300,
        1.0,
    )
    assert MemcgGroupConfig("app", low_kb=300, compressibility=0.25).compressibility == 0.25
    assert MemcgGroupConfig("app", compressibility=1.0).compressibility == 1.0

    for bad in (0, 0.0, -0.1, 1.5, float("nan")):
        with pytest.raises(ValueError, match=r"compressibility 必须在 \(0, 1\] 内"):
            MemcgGroupConfig("app", compressibility=bad)

    sim = MemcgSimulator(
        [MemcgGroupConfig("app", compressibility=0.5)],
        [MemcgMember("app_cache", 101, "app", 500, anon_kb=100, state=CACHED)],
    )
    assert sim.group_config("app").compressibility == 0.5


def test_global_link_zram_compress_config_validation():
    assert GlobalLinkConfig().zram_compress is None
    cfg = GlobalLinkConfig(zram_compress=_zc())
    assert cfg.zram_compress == _zc()
    validate_global_link_config(cfg)
    # zram_compress 加在字段表末尾：旧位置参数（到 swap_cost_some_per_mb 为止）仍兼容
    old = GlobalLinkConfig(200, 500, True, psi=GlobalLinkConfig().psi, compress_ms_per_mb=4.0, swap_cost_some_per_mb=8.0)
    assert old.zram_compress is None
    assert (old.min_kb, old.low_kb, old.protect_low) == (200, 500, True)

    with pytest.raises(ValueError, match="order 必须是 'adj' 或 'cost' 之一"):
        validate_global_link_config(
            GlobalLinkConfig(zram_compress=ZramCompressConfig(order="bad"))
        )
    with pytest.raises(ValueError, match="compress_ms_per_mb 不能为负"):
        validate_global_link_config(
            GlobalLinkConfig(zram_compress=_zc(compress_ms_per_mb=-1.0))
        )
    with pytest.raises(ValueError, match="incompressible_ms_per_mb 不能为负"):
        validate_global_link_config(
            GlobalLinkConfig(zram_compress=_zc(incompressible_ms_per_mb=float("nan")))
        )
    with pytest.raises(ValueError, match="some_per_compress_ms 不能为负"):
        validate_global_link_config(
            GlobalLinkConfig(zram_compress=_zc(some_per_compress_ms=-0.5))
        )

    groups = [MemcgGroupConfig("app")]
    members = [MemcgMember("app_cache", 101, "app", 500, anon_kb=100, state=CACHED)]
    with pytest.raises(ValueError, match="order 必须是 'adj' 或 'cost' 之一"):
        MemcgGlobalLink(
            groups,
            members,
            link=GlobalLinkConfig(zram_compress=ZramCompressConfig(order="bad")),
        )


def test_zram_compress_none_ignores_compressibility():
    """`link.zram_compress=None`（默认）：不读组 `compressibility`，非线性账本两键恒 0.0。"""
    link = MemcgGlobalLink(
        _bn_groups(),
        _bn_members(),
        config=_bn_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    step = link.step([MemcgCharge(302, anon_kb=500)], 0)
    assert step.action == KSWAPD
    # fg 的 c = 0.5 被忽略：仍按全局 compress_ratio 3.0 申请 299 kB（x − int(x/3) = 200）
    assert (step.free_kb, step.zram_used_kb, step.swapped_kb) == (500, 99, 299)
    assert step.donor_groups == ("fg",)
    assert step.protected_groups == ("bg",)
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (2.0, 0.0)
    assert (step.compress_ms, step.swap_cost_some) == (0.0, 0.0)
    assert (step.zram_compress_ms, step.zram_compress_cost_some) == (0.0, 0.0)
    sm = link.summary()
    assert (sm["global_zram_compress_ms"], sm["global_zram_compress_cost_some"]) == (0.0, 0.0)
    assert sm["sys_psi_some_avg10"] == 2.0


# ---------------------------------------------------------------------------
# 走查 BN：单组 c = 0.5（有效压缩比 1.5）
# ---------------------------------------------------------------------------


def test_walkthrough_bn_single_group_compressibility_half():
    """走查 BN：fg c = 0.5 → r_eff = 3/(3 − 0.5×2) = 1.5 → x_need 598 → 换出 300（cost 200）→ free 400 / zram 200；
    非线性压缩耗时 2.25 ms → some 增量 9.0 → 整机 some 2.0 + 9.0 = 11.0。"""
    link = MemcgGlobalLink(
        _bn_groups(),
        _bn_members(),
        config=_bn_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc()),
        free_kb=800,
    )
    step = link.step([MemcgCharge(302, anon_kb=500)], 0)
    assert step.action == KSWAPD
    assert (step.free_kb, step.zram_used_kb) == (400, 200)
    assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 300)
    assert step.donor_groups == ("fg",)
    assert step.protected_groups == ("bg",)
    assert step.under_min_kb == 0
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (11.0, 0.0)
    # 线性的 compress_ms / swap_cost_some 系数仍是 0.0（两本账并列）
    assert (step.compress_ms, step.swap_cost_some) == (0.0, 0.0)
    assert (step.zram_compress_ms, step.zram_compress_cost_some) == (2.25, 9.0)

    sm = link.summary()
    assert sm["global_reclaimed_file_kb"] == 0
    assert sm["global_swapped_kb"] == 300
    assert (sm["global_zram_compress_ms"], sm["global_zram_compress_cost_some"]) == (2.25, 9.0)
    assert sm["sys_psi_some_avg10"] == 11.0
    assert sm["sys_psi_peak_some_avg10"] == 11.0
    assert sm["sys_psi_full_avg10"] == 0.0
    assert sm["sys_psi_peak_full_avg10"] == 0.0
    assert sm["global_kswapd_steps"] == 1
    assert sm["global_ok_steps"] == 0
    assert sm["global_donor_steps"] == {"bg": 0, "fg": 1}
    assert sm["zram_peak_kb"] == 200
    # 整机换出不计组内账 / 组 PSI（组内 swapped_kb / compress_ms / psi 仍 0）
    assert sm["groups"]["fg"]["swapped_kb"] == 0
    assert sm["groups"]["fg"]["compress_ms"] == 0.0
    assert sm["groups"]["fg"]["psi_some_avg10"] == 0.0
    assert sm["groups"]["bg"]["psi_some_avg10"] == 0.0
    # 组快照是组内结算后、整机回收前时点（4.8 边界，整机回收不回写 step.groups）：
    # bg 600（bg_worker anon 600 受保护不动）；fg 900（fg_cached 300 + fg_app 100 + 本步 charge 500）
    assert (step.groups[0].usage_kb, step.groups[1].usage_kb) == (600, 900)
    # 整机回收后 fg 用量 900 − 300 = 600（读 summary 的组用量，走查 BS 也记 free_floor 400）
    assert sm["groups"]["fg"]["usage_kb"] == 600


def test_walkthrough_bn_compressibility_one_matches_no_zram():
    """对照：c = 1.0 时 r_eff = R = 3.0 → 与不配置 zram_compress 的回收行为逐字段一致（x_need 299 / free 500 /
    zram 99），只是多出非线性耗时 1.495 ms → some 5.98 → 整机 some 7.98。"""

    def build(zc):
        return MemcgGlobalLink(
            [MemcgGroupConfig("bg", low_kb=600), MemcgGroupConfig("fg", compressibility=1.0)],
            _bn_members(),
            config=_bn_config(),
            link=GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=zc),
            free_kb=800,
        )

    with_z = build(_zc())
    plain = build(None)
    s1 = with_z.step([MemcgCharge(302, anon_kb=500)], 0)
    s0 = plain.step([MemcgCharge(302, anon_kb=500)], 0)
    assert (s1.free_kb, s1.zram_used_kb, s1.swapped_kb) == (500, 99, 299)
    assert (s0.free_kb, s0.zram_used_kb, s0.swapped_kb) == (500, 99, 299)
    assert s1.action == s0.action == KSWAPD
    assert s1.donor_groups == s0.donor_groups == ("fg",)
    assert s1.protected_groups == s0.protected_groups == ("bg",)
    # c = 1.0：压缩耗时 = 299 × 5.12 / 1024 = 1.495 ms；× 4.0 = 5.98 点；叠加 kswapd 2.0 → 7.98
    assert (s1.zram_compress_ms, s1.zram_compress_cost_some) == (1.495, 5.98)
    assert s1.sys_psi_some_avg10 == 7.98
    assert (s0.zram_compress_ms, s0.zram_compress_cost_some) == (0.0, 0.0)
    assert s0.sys_psi_some_avg10 == 2.0

    sm1 = with_z.summary()
    sm0 = plain.summary()
    assert (sm1["global_zram_compress_ms"], sm1["global_zram_compress_cost_some"]) == (1.495, 5.98)
    assert (sm0["global_zram_compress_ms"], sm0["global_zram_compress_cost_some"]) == (0.0, 0.0)
    assert sm1["global_swapped_kb"] == sm0["global_swapped_kb"] == 299


# ---------------------------------------------------------------------------
# 走查 BO：两组不同 c（alpha 1.0 → r_eff 3.0；beta 0.5 → r_eff 1.5）
# ---------------------------------------------------------------------------


def test_walkthrough_bo_two_groups_different_compressibility():
    def groups():
        return [MemcgGroupConfig("alpha"), MemcgGroupConfig("beta", compressibility=0.5)]

    def members():
        return [
            MemcgMember("alpha_cached", 501, "alpha", 300, anon_kb=200, state=CACHED),
            MemcgMember("alpha_app", 502, "alpha", 0, anon_kb=0, state=ACTIVE),
            MemcgMember("beta_cached", 503, "beta", 800, anon_kb=400, state=CACHED),
        ]

    # charge 到 alpha_app（ACTIVE，不可换出）→ alpha usage 600（可换出的只有 alpha_cached 200）
    link = MemcgGlobalLink(
        groups(),
        members(),
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=600, zram_compress=_zc()),
        free_kb=700,
    )
    step = link.step([MemcgCharge(502, anon_kb=400)], 0)
    assert step.action == KSWAPD
    # alpha：gap 300、r_eff 3.0、x_need 449，但只有 200 可换 → 换出 200（cost int(200/3)=66）→ free 434 / zram 66
    # beta ：gap 166、r_eff 1.5、x_need 496 → 换出 400（cost int(400/1.5)=266）→ free 568 / zram 332
    assert (step.free_kb, step.zram_used_kb) == (568, 332)
    assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 600)
    assert step.donor_groups == ("alpha", "beta")
    assert step.protected_groups == ()
    assert step.under_min_kb == 0
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (18.0, 0.0)
    assert (step.compress_ms, step.swap_cost_some) == (0.0, 0.0)
    # 非线性耗时：alpha 200 × 5.12 / 1024 = 1.0 ms；beta (0.5×400×5.12 + 0.5×400×10.24) / 1024 = 3.0 ms
    assert (step.zram_compress_ms, step.zram_compress_cost_some) == (4.0, 16.0)

    sm = link.summary()
    assert sm["global_swapped_kb"] == 600
    assert sm["zram_peak_kb"] == 332
    assert (sm["global_zram_compress_ms"], sm["global_zram_compress_cost_some"]) == (4.0, 16.0)
    assert sm["sys_psi_some_avg10"] == 18.0
    assert sm["sys_psi_peak_some_avg10"] == 18.0
    assert sm["global_donor_steps"] == {"alpha": 1, "beta": 1}
    # 两组都被整机回收，组内账仍为 0
    assert sm["groups"]["alpha"]["swapped_kb"] == 0
    assert sm["groups"]["beta"]["swapped_kb"] == 0

    # 无 zram 对照：alpha r 3.0 换出 200（cost 66）→ free 434；beta gap 166、r 3.0、x_need 248 → 换出 248（cost 82）
    plain = MemcgGlobalLink(
        groups(),
        members(),
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=600),
        free_kb=700,
    )
    p = plain.step([MemcgCharge(502, anon_kb=400)], 0)
    assert p.action == KSWAPD
    assert (p.free_kb, p.zram_used_kb, p.swapped_kb) == (600, 148, 448)
    assert p.donor_groups == ("alpha", "beta")
    assert (p.zram_compress_ms, p.zram_compress_cost_some) == (0.0, 0.0)
    assert p.sys_psi_some_avg10 == 2.0


# ---------------------------------------------------------------------------
# 走查 BP：线性代价 + 非线性 zram 代价叠加，ok 步衰减
# ---------------------------------------------------------------------------


def test_walkthrough_bp_linear_plus_nonlinear_and_decay():
    def groups():
        return [MemcgGroupConfig("app", compressibility=0.5)]

    def members():
        return [
            MemcgMember("app_cached", 501, "app", 500, anon_kb=600, state=CACHED),
            MemcgMember("app_top", 502, "app", 0, anon_kb=100, state=ACTIVE),
        ]

    steps = [(0, [MemcgCharge(502, anon_kb=500)]), (1_000, [])]
    link = MemcgGlobalLink(
        groups(),
        members(),
        config=_bn_config(),
        link=GlobalLinkConfig(
            min_kb=300,
            low_kb=600,
            compress_ms_per_mb=5.12,
            swap_cost_some_per_mb=2.0,
            zram_compress=_zc(),
        ),
        free_kb=1_000,
    )
    s1, s2 = link.run(steps)

    # 步 1：free 500 → gap 100 → r_eff 1.5 → x_need 298 → 换出 298（cost 198）→ free 600 / zram 198
    assert s1.action == KSWAPD
    assert (s1.free_kb, s1.zram_used_kb, s1.swapped_kb) == (600, 198, 298)
    assert s1.donor_groups == ("app",)
    # 线性：compress 298 × 5.12 / 1024 = 1.49 ms；some 298 × 2.0 / 1024 = 0.582 → some 2.0 + 0.582 = 2.582
    assert (s1.compress_ms, s1.swap_cost_some) == (1.49, 0.582)
    # 非线性：compress_ms(298, 0.5) = 2.235 ms → some 8.94，在线性之后叠加 → 2.582 + 8.94 = 11.522
    assert (s1.zram_compress_ms, s1.zram_compress_cost_some) == (2.235, 8.94)
    assert (s1.sys_psi_some_avg10, s1.sys_psi_full_avg10) == (11.522, 0.0)

    # 步 2：free 600 == low → OK，some 按 decay_factor 0.5 衰减；无换出 → 非线性两键 0.0
    assert s2.action == OK
    assert (s2.free_kb, s2.zram_used_kb, s2.swapped_kb) == (600, 198, 0)
    assert s2.donor_groups == ()
    assert (s2.compress_ms, s2.swap_cost_some) == (0.0, 0.0)
    assert (s2.zram_compress_ms, s2.zram_compress_cost_some) == (0.0, 0.0)
    assert s2.sys_psi_some_avg10 == round(11.522 * 0.5, 3) == 5.761
    assert s2.sys_psi_full_avg10 == 0.0

    sm = link.summary()
    assert sm["global_swapped_kb"] == 298
    assert sm["global_compress_ms"] == 1.49
    assert sm["global_swap_cost_some"] == 0.582
    assert (sm["global_zram_compress_ms"], sm["global_zram_compress_cost_some"]) == (2.235, 8.94)
    assert sm["sys_psi_some_avg10"] == 5.761
    assert sm["sys_psi_peak_some_avg10"] == 11.522
    assert sm["sys_psi_full_avg10"] == 0.0
    assert sm["sys_psi_peak_full_avg10"] == 0.0
    assert sm["global_kswapd_steps"] == 1
    assert sm["global_ok_steps"] == 1
    assert sm["global_direct_steps"] == 0
    assert sm["under_min_steps"] == 0
    assert sm["zram_peak_kb"] == 198

    # 线性-only 对照（不配 zram_compress）：x_need 149 → 换出 149（cost 49）→ free 600 / zram 49；
    # compress_ms 0.745、swap_cost_some 0.291 → some 2.291
    linear = MemcgGlobalLink(
        groups(),
        members(),
        config=_bn_config(),
        link=GlobalLinkConfig(
            min_kb=300, low_kb=600, compress_ms_per_mb=5.12, swap_cost_some_per_mb=2.0
        ),
        free_kb=1_000,
    )
    t1, t2 = linear.run(steps)
    assert (t1.free_kb, t1.zram_used_kb, t1.swapped_kb) == (600, 49, 149)
    assert (t1.compress_ms, t1.swap_cost_some) == (0.745, 0.291)
    assert (t1.zram_compress_ms, t1.zram_compress_cost_some) == (0.0, 0.0)
    assert t1.sys_psi_some_avg10 == 2.291
    assert t2.action == OK
    assert t2.sys_psi_some_avg10 == round(t1.sys_psi_some_avg10 * 0.5, 3)


# ---------------------------------------------------------------------------
# 走查 BQ：zram 上限饱和 → under_min_kb 缺口
# ---------------------------------------------------------------------------


def test_walkthrough_bq_zram_limit_saturation_and_under_min():
    link = MemcgGlobalLink(
        [MemcgGroupConfig("app", compressibility=0.5)],
        [MemcgMember("app_cache", 101, "app", 500, anon_kb=400, state=CACHED)],
        config=MemcgConfig(zram_limit_kb=100, compress_ratio=3.0),
        link=GlobalLinkConfig(min_kb=100, low_kb=500, zram_compress=_zc()),
        free_kb=600,
    )
    s1 = link.step([MemcgCharge(101, anon_kb=300)], 0)
    # 步 1：free 300 → gap 200 → x_need 598，但 zram 只剩 100 kB → orig_capacity int(100×1.5)=150
    # → 换出 150（cost 100）→ free 350 / zram 100（饱和）
    assert s1.action == KSWAPD
    assert (s1.free_kb, s1.zram_used_kb) == (350, 100)
    assert (s1.reclaimed_file_kb, s1.swapped_kb) == (0, 150)
    assert s1.donor_groups == ("app",)
    assert s1.under_min_kb == 0
    assert (s1.sys_psi_some_avg10, s1.sys_psi_full_avg10) == (6.5, 0.0)
    assert (s1.compress_ms, s1.swap_cost_some) == (0.0, 0.0)
    # compress_ms(150, 0.5) = (75×5.12 + 75×10.24) / 1024 = 1.125 ms → some 4.5 → 2.0 + 4.5 = 6.5
    assert (s1.zram_compress_ms, s1.zram_compress_cost_some) == (1.125, 4.5)

    s2 = link.step([MemcgCharge(101, anon_kb=300)], 1_000)
    # 步 2：free 50 < min 100 → DIRECT_RECLAIM；zram 已满（zram_free 0）→ 换出 0 → 缺口 50
    assert s2.action == DIRECT_RECLAIM
    assert (s2.free_kb, s2.zram_used_kb) == (50, 100)
    assert (s2.reclaimed_file_kb, s2.swapped_kb) == (0, 0)
    assert s2.donor_groups == ()
    assert s2.under_min_kb == 50
    assert (s2.compress_ms, s2.swap_cost_some) == (0.0, 0.0)
    assert (s2.zram_compress_ms, s2.zram_compress_cost_some) == (0.0, 0.0)
    # direct 步 some +15.0 → 6.5 + 15.0 = 21.5；连续 direct 仅 1 步（阈值 2）→ full 仍 0.0
    assert (s2.sys_psi_some_avg10, s2.sys_psi_full_avg10) == (21.5, 0.0)

    sm = link.summary()
    assert sm["global_swapped_kb"] == 150
    assert (sm["global_zram_compress_ms"], sm["global_zram_compress_cost_some"]) == (1.125, 4.5)
    assert sm["sys_psi_some_avg10"] == 21.5
    assert sm["sys_psi_peak_some_avg10"] == 21.5
    assert sm["sys_psi_full_avg10"] == 0.0
    assert sm["under_min_steps"] == 1
    assert sm["global_kswapd_steps"] == 1
    assert sm["global_direct_steps"] == 1
    assert sm["zram_peak_kb"] == 100
    assert sm["free_kb"] == 50


# ---------------------------------------------------------------------------
# 走查 BR：组内 high 回收不看 compressibility、不走非线性账本
# ---------------------------------------------------------------------------


def test_walkthrough_br_group_internal_reclaim_ignores_compressibility():
    link = MemcgGlobalLink(
        [MemcgGroupConfig("app", high_kb=200, compressibility=0.5)],
        [MemcgMember("app_cache", 501, "app", 500, anon_kb=300, state=CACHED)],
        config=_bn_config(),
        link=GlobalLinkConfig(min_kb=0, low_kb=0, zram_compress=_zc()),
        free_kb=1_000,
    )
    step = link.step([MemcgCharge(501, anon_kb=200)], 0)
    # 组内 high 200：usage 500 → 回收 300 → 按默认 compress_ratio 3.0 换出 300（zram 100，而非 c=0.5 的 200）
    assert step.action == OK
    assert (step.free_kb, step.zram_used_kb) == (1_000, 100)
    assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 0)
    assert step.donor_groups == ()
    assert step.protected_groups == ()
    assert step.under_min_kb == 0
    assert (step.zram_compress_ms, step.zram_compress_cost_some) == (0.0, 0.0)
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (0.0, 0.0)

    g = step.groups[0]
    assert g.group == "app"
    assert (g.high_hit, g.high_throttled, g.max_hit) == (True, False, False)
    assert (g.reclaimed_file_kb, g.swapped_kb) == (0, 300)
    assert g.usage_kb == 200
    # 组内 PSI 记 direct（15.0），整机 PSI 仍是 0（整机没动）
    assert (g.psi_some_avg10, g.psi_full_avg10) == (15.0, 0.0)
    assert (g.compress_ms, g.swap_cost_some) == (0.0, 0.0)

    sm = link.summary()
    assert sm["global_swapped_kb"] == 0
    assert (sm["global_zram_compress_ms"], sm["global_zram_compress_cost_some"]) == (0.0, 0.0)
    assert sm["sys_psi_some_avg10"] == 0.0
    assert sm["groups"]["app"]["psi_some_avg10"] == 15.0
    assert sm["zram_peak_kb"] == 100


# ---------------------------------------------------------------------------
# 走查 BS：代价-收益行指标 + 扁平化 / 网格两新键
# ---------------------------------------------------------------------------


def test_walkthrough_bs_cost_benefit_rows_and_flatten():
    report = run_memcg_global_cost_benefit_scan(
        _bn_groups(),
        _bn_members,
        [(0, [MemcgCharge(302, anon_kb=500)])],
        low_kb=(400, 500),
        protect_low=(True,),
        config=_bn_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc()),
        free_kb=800,
    )
    assert len(report) == 2
    r400 = report.find(400, True)
    r500 = report.find(500, True)

    # low 400：gap 100 → r_eff 1.5 → x_need 298 → 换出 298（cost 198）→ free 400 / zram 198
    assert r400.low_kb == 400
    assert r400.free_floor_kb == 400
    assert (r400.reclaimed_file_kb, r400.swapped_kb) == (0, 298)
    assert r400.zram_peak_kb == 198
    assert (r400.compress_ms, r400.swap_cost_some) == (0.0, 0.0)
    assert (r400.zram_compress_ms, r400.zram_compress_cost_some) == (2.235, 8.94)
    assert (r400.sys_psi_some_avg10, r400.sys_psi_peak_some_avg10) == (10.94, 10.94)
    assert (r400.sys_psi_full_avg10, r400.sys_psi_peak_full_avg10) == (0.0, 0.0)
    assert (r400.protected_steps_total, r400.donor_steps_total) == (1, 1)
    assert (r400.under_min_steps, r400.under_min_peak_kb) == (0, 0)
    assert r400.total_reclaimed_kb == 298

    # low 500：gap 200 → x_need 598 → 换出 300（cost 200）→ free 400 / zram 200
    assert r500.free_floor_kb == 400
    assert (r500.reclaimed_file_kb, r500.swapped_kb) == (0, 300)
    assert r500.zram_peak_kb == 200
    assert (r500.compress_ms, r500.swap_cost_some) == (0.0, 0.0)
    assert (r500.zram_compress_ms, r500.zram_compress_cost_some) == (2.25, 9.0)
    assert (r500.sys_psi_some_avg10, r500.sys_psi_peak_some_avg10) == (11.0, 11.0)
    assert (r500.sys_psi_full_avg10, r500.sys_psi_peak_full_avg10) == (0.0, 0.0)
    assert (r500.protected_steps_total, r500.donor_steps_total) == (1, 1)
    assert (r500.under_min_steps, r500.under_min_peak_kb) == (0, 0)
    assert r500.total_reclaimed_kb == 300

    # 两新键可进 pareto / score（越小越好）：low 400 在 zram_compress_ms 上严格更小 → 支配 low 500
    assert report.pareto(("zram_compress_ms", "under_min_peak_kb")) == [r400]
    ranked = report.score({"zram_compress_cost_some": 1.0})
    assert [row for row, _ in ranked] == [r400, r500]
    assert [score for _, score in ranked] == [0.0, 1.0]

    # 扁平化 / 网格点 summary 含两新键（GLOBAL_SUMMARY_KEYS 19 键）
    flat = report.grid.points[0].summary
    assert flat["global_zram_compress_ms"] == 2.235
    assert flat["global_zram_compress_cost_some"] == 8.94
    assert flat["global_swapped_kb"] == 298
    assert flat["free_floor_kb"] == 400

    res = run_memcg_global_grid(
        _bn_groups(),
        _bn_members,
        [(0, [MemcgCharge(302, anon_kb=500)])],
        {"link.low_kb": [500]},
        config=_bn_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc()),
        free_kb=800,
    )
    assert res.values("global_zram_compress_ms") == [2.25]
    assert res.values("global_zram_compress_cost_some") == [9.0]
    assert res.values("sys_psi_some_avg10") == [11.0]


def test_walkthrough_bt_mixed_compressibility_donors_in_one_step():
    """走查 BT：low 500 + `protect_low=False` → 供体 fg(900) → bg(600)：fg 只有 300 可按 r_eff 1.5 换出（cost 200，
    free 400）仍差 100 → 缺口递补给 bg（c=1.0、r_eff 3.0、x_need 149、cost 49）→ free 500；一步内混合两种压缩比：
    `zram_compress_ms = 2.25 + 0.745 = 2.995` → `11.98` 点 → some `2.0 + 11.98 = 13.98`。"""
    link = MemcgGlobalLink(
        _bn_groups(),
        _bn_members(),
        config=_bn_config(),
        link=GlobalLinkConfig(
            min_kb=200, low_kb=500, protect_low=False, zram_compress=_zc()
        ),
        free_kb=800,
    )
    step = link.step([MemcgCharge(302, anon_kb=500)], 0)
    assert step.action == KSWAPD
    assert (step.free_kb, step.zram_used_kb) == (500, 249)
    assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 449)
    assert step.donor_groups == ("fg", "bg")
    assert step.protected_groups == ()
    assert step.under_min_kb == 0
    assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (13.98, 0.0)
    assert (step.compress_ms, step.swap_cost_some) == (0.0, 0.0)
    assert (step.zram_compress_ms, step.zram_compress_cost_some) == (2.995, 11.98)
    # 组快照仍是整机回收前时点：bg 600 / fg 900
    assert (step.groups[0].usage_kb, step.groups[1].usage_kb) == (600, 900)

    sm = link.summary()
    assert sm["global_swapped_kb"] == 449
    assert (sm["global_zram_compress_ms"], sm["global_zram_compress_cost_some"]) == (2.995, 11.98)
    assert sm["sys_psi_some_avg10"] == 13.98
    assert sm["sys_psi_peak_some_avg10"] == 13.98
    assert sm["sys_psi_full_avg10"] == 0.0
    assert sm["global_kswapd_steps"] == 1
    assert sm["global_donor_steps"] == {"bg": 1, "fg": 1}
    assert sm["zram_peak_kb"] == 249
    # 整机回收后用量（summary 时点）：fg 900 − 300 = 600、bg 600 − 149 = 451；组内账仍不动
    assert (sm["groups"]["bg"]["usage_kb"], sm["groups"]["fg"]["usage_kb"]) == (451, 600)
    assert sm["groups"]["bg"]["swapped_kb"] == 0
    assert sm["groups"]["fg"]["swapped_kb"] == 0
    assert sm["groups"]["bg"]["compress_ms"] == 0.0
    assert sm["groups"]["fg"]["psi_some_avg10"] == 0.0

    # 4 点扫描（low_kb × protect_low）：第 4 行即本走查
    report = run_memcg_global_cost_benefit_scan(
        _bn_groups(),
        _bn_members,
        [(0, [MemcgCharge(302, anon_kb=500)])],
        low_kb=(400, 500),
        protect_low=(True, False),
        config=_bn_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc()),
        free_kb=800,
    )
    assert [r.swapped_kb for r in report.rows] == [298, 298, 300, 449]
    assert [r.free_floor_kb for r in report.rows] == [400, 400, 400, 500]
    assert [r.zram_peak_kb for r in report.rows] == [198, 198, 200, 249]
    assert [r.zram_compress_ms for r in report.rows] == [2.235, 2.235, 2.25, 2.995]
    assert [r.zram_compress_cost_some for r in report.rows] == [8.94, 8.94, 9.0, 11.98]
    assert [r.sys_psi_some_avg10 for r in report.rows] == [10.94, 10.94, 11.0, 13.98]
    assert [r.protected_steps_total for r in report.rows] == [1, 0, 1, 0]
    assert [r.donor_steps_total for r in report.rows] == [1, 1, 1, 2]
    row4 = report.find(500, False)
    assert (row4.zram_compress_ms, row4.zram_compress_cost_some) == (2.995, 11.98)
    assert report.pareto(("zram_compress_ms", "under_min_peak_kb")) == [
        report.find(400, True)
    ]


def test_zram_some_zero_does_not_raise_peak():
    """`some_per_compress_ms = 0`：仍记 zram_compress_ms，但 cost_some 0.0 不调用 add_some、不刷新 some 峰值。"""
    link = MemcgGlobalLink(
        _bn_groups(),
        _bn_members(),
        config=_bn_config(),
        link=GlobalLinkConfig(
            min_kb=200, low_kb=500, zram_compress=_zc(some_per_compress_ms=0.0)
        ),
        free_kb=800,
    )
    step = link.step([MemcgCharge(302, anon_kb=500)], 0)
    assert (step.zram_compress_ms, step.zram_compress_cost_some) == (2.25, 0.0)
    assert step.sys_psi_some_avg10 == 2.0
    sm = link.summary()
    assert sm["sys_psi_some_avg10"] == 2.0
    assert sm["sys_psi_peak_some_avg10"] == 2.0
    assert (sm["global_zram_compress_ms"], sm["global_zram_compress_cost_some"]) == (2.25, 0.0)
