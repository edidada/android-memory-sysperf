"""整机联动 what-if 的 LMKD 兜底轴 `link.lmkd.*` 与扁平化 Lmkd 指标（`memcg_global_whatif.py`）测试（knowledge/04 第 4.15 节，7.30）。

覆盖：轴解析与规范名（`link.lmkd.min_adj / kill_timeout_ms / kill_heaviest` 三字段，`LMKD_FIELDS` 由 dataclass 字段推导）、
非法轴名报错（`link.lmkd.bogus` / `link.lmkd.` / `link.lmkd` / 无前缀 `lmkd.min_adj`）、`GLOBAL_SUMMARY_KEYS` 21 键
（旧 19 键 + `lmkd_kills / lmkd_blocked_steps`）、`apply_global_axes` frozen replace（不改原 link / 原 lmkd）、
走查 CM（CI 底座上 `link.lmkd.min_adj [750, 800, 850]`：750 与 800 等价、850 只剩 1 杀 + `no_victim`）、
走查 CN（同 adj 不等体重：`link.lmkd.kill_heaviest [True, False]` → 1 杀释放 400 vs 3 杀释放 100+100+400）、
走查 CO（`link.lmkd.kill_timeout_ms [0, 1000, 2000]`：无冷却直接补满、冷却挡两步、冷却挡到 free 只剩 100）、
走查 CP（`min_adj × kill_timeout_ms` 2×2 + marginal / pivot / pivot_n / pareto / score / find / rows）、
走查 CQ（`flatten_global_link_summary` 把 `lmkd_blocked_reason_counts` 摊成固定两列、`lmkd=None` 零值基线、
基准 lmkd 透传到非 lmkd 轴）、走查 CR（扫 `link.lmkd.*` 但基准 lmkd=None、LinkLmkdConfig 校验报错、
`参数组合 {...} 非法:` 包装与 `__cause__`、`max_points` 上限、min_adj 边界 0 / 1000 合法值）。

数值全部由 `memcg.py` + `memcg_global.py` 的确定性规则手算（与 7.29 走查 CI 同口径），不依赖 pytest 以外任何库。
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
)
from sysperf.memcg_global_whatif import (
    GLOBAL_SUMMARY_KEYS,
    LMKD_AXIS_PREFIX,
    LMKD_BLOCKED_REASONS,
    LMKD_FIELDS,
    apply_global_axes,
    canonical_global_axis_name,
    flatten_global_link_summary,
    parse_global_axis,
    run_memcg_global_grid,
)
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD


# ---------------------------------------------------------------------------
# 公共场景：7.29 走查 CI 的底座（单组 app；v1 adj 900 / v2 adj 800 各 100 kB；top ACTIVE 0 kB）
# ---------------------------------------------------------------------------


def _ci_groups():
    return [MemcgGroupConfig("app")]


def _ci_members():
    return [
        MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
        MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _ci_steps():
    # ts 0：top 涨 anon 200 → 宿主 free 200 → 0；ts 500 / 1000 不再涨
    return [
        (0, [MemcgCharge(103, anon_kb=200)]),
        (500, []),
        (1000, []),
    ]


def _ci_config():
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)


def _ci_link(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True, *, min_kb=200, low_kb=500):
    """CI 底座 link：min 200 / low 500，lmkd 默认 min_adj 800 / timeout 1000 / 重的先杀。"""
    return GlobalLinkConfig(
        min_kb=min_kb,
        low_kb=low_kb,
        lmkd=LinkLmkdConfig(
            min_adj=min_adj, kill_timeout_ms=kill_timeout_ms, kill_heaviest=kill_heaviest
        ),
    )


def _run(axes, *, link=None, groups=None, members_factory=None, steps=None, free_kb=200, max_points=256):
    return run_memcg_global_grid(
        groups if groups is not None else _ci_groups(),
        members_factory if members_factory is not None else _ci_members,
        steps if steps is not None else _ci_steps(),
        axes,
        config=_ci_config(),
        link=link if link is not None else _ci_link(),
        free_kb=free_kb,
        max_points=max_points,
    )


# ---------------------------------------------------------------------------
# 走查 CM 的对手场景（CN）：三个 adj 900 的候选，体重 100 / 100 / 400
# ---------------------------------------------------------------------------


def _cn_members():
    return [
        MemcgMember("l1", 301, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("l2", 302, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("h", 303, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("top", 304, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _cn_steps():
    # ts 0：top 涨 anon 500 → 宿主 free 500 → 0，组用量 1100
    return [(0, [MemcgCharge(304, anon_kb=500)])]


def _cn_link(kill_heaviest=True, kill_timeout_ms=0, min_adj=900):
    return GlobalLinkConfig(
        min_kb=300,
        low_kb=500,
        lmkd=LinkLmkdConfig(
            min_adj=min_adj, kill_timeout_ms=kill_timeout_ms, kill_heaviest=kill_heaviest
        ),
    )


def _cn_grid_link():
    return _cn_link(kill_heaviest=True, kill_timeout_ms=0, min_adj=900)


# ---------------------------------------------------------------------------
# 轴解析、常量与 apply_global_axes（走查 CM 的口径部分）
# ---------------------------------------------------------------------------


def test_parse_global_axis_lmkd_fields_and_validation():
    assert LMKD_AXIS_PREFIX == "link.lmkd."
    assert LMKD_FIELDS == {"min_adj", "kill_timeout_ms", "kill_heaviest"}
    assert LMKD_BLOCKED_REASONS == ("kill_timeout", "no_victim")

    # 三字段 parse / canonical 往返
    for field in ("min_adj", "kill_timeout_ms", "kill_heaviest"):
        name = f"link.lmkd.{field}"
        assert parse_global_axis(name) == ("lmkd", "", field)
        assert canonical_global_axis_name(name) == name

    # 非法轴名：未知字段 / 空字段 / 缺字段 / 无 link. 前缀
    with pytest.raises(ValueError, match="未知的 LinkLmkdConfig 轴字段"):
        parse_global_axis("link.lmkd.bogus")
    with pytest.raises(ValueError, match="未知的 LinkLmkdConfig 轴字段"):
        parse_global_axis("link.lmkd.")
    with pytest.raises(ValueError, match="未知的 GlobalLinkConfig 轴字段"):
        parse_global_axis("link.lmkd")
    with pytest.raises(ValueError, match="无法识别的轴名"):
        parse_global_axis("lmkd.min_adj")
    # zram_compress. 前缀先判：link.zram_compress.min_adj 仍归 ZramCompressConfig 报错
    with pytest.raises(ValueError, match="未知的 ZramCompressConfig 轴字段"):
        parse_global_axis("link.zram_compress.min_adj")
    # 报错文案提示新轴
    with pytest.raises(ValueError, match=r"link\.lmkd\.<字段>") as exc:
        parse_global_axis("link.what")
    assert "link.zram_compress.<字段>" in str(exc.value)

    # GLOBAL_SUMMARY_KEYS 19 → 21：两新键在末尾、整体无重复
    assert len(GLOBAL_SUMMARY_KEYS) == 21
    assert len(set(GLOBAL_SUMMARY_KEYS)) == 21
    assert GLOBAL_SUMMARY_KEYS[-2:] == ("lmkd_kills", "lmkd_blocked_steps")
    assert "lmkd_blocked_reason_counts" not in GLOBAL_SUMMARY_KEYS
    assert "lmkd_killed_pids" not in GLOBAL_SUMMARY_KEYS

    # apply_global_axes：frozen replace，不改原 link / 原 lmkd，其他字段原样保留
    groups = _ci_groups()
    base = _ci_link()
    g2, l2 = apply_global_axes(
        groups,
        base,
        {
            "link.lmkd.min_adj": 850,
            "link.lmkd.kill_timeout_ms": 0,
            "link.lmkd.kill_heaviest": False,
        },
    )
    assert isinstance(l2.lmkd, LinkLmkdConfig)
    assert (l2.lmkd.min_adj, l2.lmkd.kill_timeout_ms, l2.lmkd.kill_heaviest) == (850, 0, False)
    assert l2.lmkd is not base.lmkd
    assert (l2.min_kb, l2.low_kb, l2.protect_low) == (base.min_kb, base.low_kb, base.protect_low)
    assert base.lmkd == LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000)
    assert [g.name for g in g2] == ["app"]

    # 只覆盖一个 lmkd 字段时其余字段沿用基准
    _, l3 = apply_global_axes(groups, base, {"link.lmkd.min_adj": 900})
    assert (l3.lmkd.min_adj, l3.lmkd.kill_timeout_ms, l3.lmkd.kill_heaviest) == (900, 1000, True)
    assert base.lmkd.min_adj == 800

    # 基准 lmkd=None：扫任一 link.lmkd.* 轴都报「需要 base link 已配置 lmkd」
    no_lmkd = GlobalLinkConfig(min_kb=200, low_kb=500)
    assert no_lmkd.lmkd is None
    for axis, value in (
        ("link.lmkd.min_adj", 900),
        ("link.lmkd.kill_timeout_ms", 0),
        ("link.lmkd.kill_heaviest", False),
    ):
        with pytest.raises(
            ValueError,
            match=r"link\.lmkd\.\* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）",
        ):
            apply_global_axes(groups, no_lmkd, {axis: value})


# ---------------------------------------------------------------------------
# 走查 CM：CI 底座上 link.lmkd.min_adj [750, 800, 850]
# ---------------------------------------------------------------------------


def test_walkthrough_cm_min_adj_axis_on_ci_base():
    res = _run({"link.lmkd.min_adj": [750, 800, 850]})
    assert res.axis_names == ("link.lmkd.min_adj",)
    assert len(res) == 3
    assert [p.params for p in res.points] == [
        {"link.lmkd.min_adj": 750},
        {"link.lmkd.min_adj": 800},
        {"link.lmkd.min_adj": 850},
    ]

    # 750 与 800 完全等价：v2 的 adj=800 在两个阈值下都够格（步 3 补满 200）
    assert res.values("lmkd_kills") == [2, 2, 1]
    assert res.values("lmkd_blocked_steps") == [2, 2, 3]
    assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [2, 2, 2]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 1]
    assert res.values("under_min_steps") == [2, 2, 3]
    assert res.values("free_kb") == [200, 200, 100]
    assert res.values("free_floor_kb") == [100, 100, 100]
    assert res.values("sys_psi_some_avg10") == [14.4, 14.4, 36.0]
    assert res.values("sys_psi_full_avg10") == [4.8, 4.8, 12.0]
    assert res.values("sys_psi_peak_some_avg10") == [36.0, 36.0, 36.0]
    assert res.values("sys_psi_peak_full_avg10") == [12.0, 12.0, 12.0]
    assert res.values("group.app.usage_kb") == [200, 200, 300]
    assert res.values("under_min_peak_kb") == [100, 100, 100]
    assert res.values("first_under_min_step") == [1, 1, 1]
    assert res.values("global_direct_steps") == [3, 3, 3]
    assert res.values("global_kswapd_steps") == [0, 0, 0]
    assert res.values("global_ok_steps") == [0, 0, 0]
    assert res.values("protected_steps_total") == [0, 0, 0]

    p750, p800, p850 = res.points
    assert p750.under_min_steps == (1, 2)
    assert p800.under_min_steps == (1, 2)
    assert p850.under_min_steps == (1, 2, 3)
    # 750 / 800：步 1 杀 v1(101)、步 3 杀 v2(102)；850：只杀 v1，v2 adj 800 < 850 永远不够格。
    # 点 summary 是扁平化字典：只有标量键 `lmkd_killed_pids` 不进（要看 pid 列表需直接构造 MemcgGlobalLink）
    assert p750.summary["lmkd_kills"] == 2
    assert p750.summary["lmkd_blocked_reason_counts.kill_timeout"] == 2
    assert p750.summary["lmkd_blocked_reason_counts.no_victim"] == 0
    assert p800.summary["lmkd_blocked_reason_counts.kill_timeout"] == 2
    assert p850.summary["lmkd_kills"] == 1
    assert p850.summary["lmkd_blocked_reason_counts.kill_timeout"] == 2
    assert p850.summary["lmkd_blocked_reason_counts.no_victim"] == 1
    assert "lmkd_killed_pids" not in p850.summary
    assert "lmkd_blocked_reason_counts" not in p850.summary


# ---------------------------------------------------------------------------
# 走查 CN：同 adj 不等体重 → kill_heaviest True 杀 1 个（重）vs False 杀 3 个（pid 小优先）
# ---------------------------------------------------------------------------


def test_walkthrough_cn_kill_heaviest_axis():
    res = run_memcg_global_grid(
        _ci_groups(),
        _cn_members,
        _cn_steps(),
        {"link.lmkd.kill_heaviest": [True, False]},
        config=_ci_config(),
        link=_cn_grid_link(),
        free_kb=500,
    )
    assert res.axis_names == ("link.lmkd.kill_heaviest",)
    assert len(res) == 2
    assert [p.params for p in res.points] == [
        {"link.lmkd.kill_heaviest": True},
        {"link.lmkd.kill_heaviest": False},
    ]

    assert res.values("lmkd_kills") == [1, 3]
    assert res.values("lmkd_blocked_steps") == [0, 0]
    assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [0, 0]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0]
    assert res.values("under_min_steps") == [0, 0]
    assert res.values("under_min_peak_kb") == [0, 0]
    assert res.values("first_under_min_step") == [None, None]
    assert res.values("free_kb") == [400, 600]
    assert res.values("free_floor_kb") == [400, 600]
    assert res.values("sys_psi_some_avg10") == [6.0, 0.96]
    assert res.values("sys_psi_full_avg10") == [0.0, 0.0]
    assert res.values("sys_psi_peak_some_avg10") == [15.0, 15.0]
    assert res.values("sys_psi_peak_full_avg10") == [0.0, 0.0]
    assert res.values("group.app.usage_kb") == [700, 500]
    assert res.values("global_direct_steps") == [1, 1]
    assert res.values("global_kswapd_steps") == [0, 0]
    assert res.values("global_ok_steps") == [0, 0]
    assert res.values("global_swapped_kb") == [0, 0]
    assert res.values("global_reclaimed_file_kb") == [0, 0]
    assert res.values("global_donor_steps_total") == [0, 0]
    assert res.values("protected_steps_total") == [0, 0]

    # 直接构造两步看击杀明细：True 先杀最重的 h(303) 释放 400 → free 400 >= 300 停
    heavy = MemcgGlobalLink(
        _ci_groups(),
        _cn_members(),
        config=_ci_config(),
        link=_cn_grid_link(),
        free_kb=500,
    )
    s = heavy.step([MemcgCharge(304, anon_kb=500)], 0)
    assert s.action == DIRECT_RECLAIM
    assert (s.free_kb, s.swapped_kb, s.reclaimed_file_kb) == (400, 0, 0)
    assert s.kills == (
        GlobalLinkKill(
            ts_ms=0,
            group="app",
            pid=303,
            name="h",
            oom_score_adj=900,
            freed_kb=400,
            reason=LMKD_UNDER_MIN_REASON,
        ),
    )
    # observe direct 15.0 → 击杀后 relieve 一次 → some 6.0、full 0.0
    assert (s.sys_psi_some_avg10, s.sys_psi_full_avg10) == (6.0, 0.0)
    assert s.blocked_reason is None and s.under_min_kb == 0
    assert s.groups[0].usage_kb == 1100
    sm_heavy = heavy.summary()
    assert (sm_heavy["lmkd_kills"], sm_heavy["lmkd_blocked_steps"]) == (1, 0)
    assert sm_heavy["lmkd_killed_pids"] == [303]
    assert sm_heavy["groups"]["app"]["usage_kb"] == 700

    # False：同分按 pid 小优先 → l1(301) 100 → l2(302) 100 → h(303) 400，free 600 才停
    light = MemcgGlobalLink(
        _ci_groups(),
        _cn_members(),
        config=_ci_config(),
        link=_cn_link(False),
        free_kb=500,
    )
    s2 = light.step([MemcgCharge(304, anon_kb=500)], 0)
    assert s2.action == DIRECT_RECLAIM
    assert s2.free_kb == 600
    assert [(k.pid, k.name, k.freed_kb) for k in s2.kills] == [
        (301, "l1", 100),
        (302, "l2", 100),
        (303, "h", 400),
    ]
    # 三连杀：15.0 → 6.0 → 2.4 → 0.96
    assert (round(s2.sys_psi_some_avg10, 3), s2.sys_psi_full_avg10) == (0.96, 0.0)
    assert s2.blocked_reason is None and s2.under_min_kb == 0
    assert s2.groups[0].usage_kb == 1100
    sm_light = light.summary()
    assert (sm_light["lmkd_kills"], sm_light["lmkd_blocked_steps"]) == (3, 0)
    assert sm_light["lmkd_killed_pids"] == [301, 302, 303]
    assert sm_light["groups"]["app"]["usage_kb"] == 500


# ---------------------------------------------------------------------------
# 走查 CO：CI 底座上 link.lmkd.kill_timeout_ms [0, 1000, 2000]
# ---------------------------------------------------------------------------


def test_walkthrough_co_kill_timeout_ms_axis():
    res = _run({"link.lmkd.kill_timeout_ms": [0, 1000, 2000]})
    assert res.axis_names == ("link.lmkd.kill_timeout_ms",)
    assert [p.params for p in res.points] == [
        {"link.lmkd.kill_timeout_ms": 0},
        {"link.lmkd.kill_timeout_ms": 1000},
        {"link.lmkd.kill_timeout_ms": 2000},
    ]

    # timeout 0：同一步连杀 v1+v2 补满 → 后两步 kswapd；timeout 1000 = 7.29 CI；
    # timeout 2000：步 1 杀 v1 后冷却挡住，步 2 / 步 3 都还差 1000 ms → 3 步全 blocked、free 只剩 100
    assert res.values("lmkd_kills") == [2, 2, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3]
    assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [0, 2, 3]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 0]
    assert res.values("under_min_steps") == [0, 2, 3]
    assert res.values("free_kb") == [200, 200, 100]
    assert res.values("free_floor_kb") == [200, 100, 100]
    assert res.values("sys_psi_some_avg10") == [6.4, 14.4, 36.0]
    assert res.values("sys_psi_full_avg10") == [0.0, 4.8, 12.0]
    assert res.values("sys_psi_peak_some_avg10") == [15.0, 36.0, 36.0]
    assert res.values("sys_psi_peak_full_avg10") == [0.0, 12.0, 12.0]
    assert res.values("group.app.usage_kb") == [200, 200, 300]
    assert res.values("global_direct_steps") == [1, 3, 3]
    assert res.values("global_kswapd_steps") == [2, 0, 0]
    assert res.values("global_ok_steps") == [0, 0, 0]
    assert res.values("under_min_peak_kb") == [0, 100, 100]
    assert res.values("first_under_min_step") == [None, 1, 1]

    p0, p1000, p2000 = res.points
    assert p0.under_min_steps == ()
    assert p1000.under_min_steps == (1, 2)
    assert p2000.under_min_steps == (1, 2, 3)
    # 点 summary 是扁平化字典：reason 计数摊成两列，未出现的原因列仍为 0
    assert p0.summary["lmkd_blocked_reason_counts.kill_timeout"] == 0
    assert p0.summary["lmkd_blocked_reason_counts.no_victim"] == 0
    assert p1000.summary["lmkd_blocked_reason_counts.kill_timeout"] == 2
    assert p1000.summary["lmkd_blocked_reason_counts.no_victim"] == 0
    assert p2000.summary["lmkd_blocked_reason_counts.kill_timeout"] == 3
    assert p2000.summary["lmkd_blocked_reason_counts.no_victim"] == 0

    # 步级明细（timeout 0）：步 1 连杀 2 次后 free 200 → 步 2 / 步 3 kswapd，some 2.4 → 4.4 → 6.4
    zero = MemcgGlobalLink(
        _ci_groups(), _ci_members(), config=_ci_config(), link=_ci_link(kill_timeout_ms=0), free_kb=200
    )
    t0 = zero.step([MemcgCharge(103, anon_kb=200)], 0)
    assert t0.action == DIRECT_RECLAIM
    assert [k.pid for k in t0.kills] == [101, 102]
    assert t0.free_kb == 200 and t0.blocked_reason is None and t0.under_min_kb == 0
    assert (round(t0.sys_psi_some_avg10, 3), t0.sys_psi_full_avg10) == (2.4, 0.0)
    t1 = zero.step([], 500)
    assert t1.action == KSWAPD and t1.kills == () and t1.blocked_reason is None
    assert (t1.free_kb, t1.under_min_kb) == (200, 0)
    assert (t1.sys_psi_some_avg10, t1.sys_psi_full_avg10) == (4.4, 0.0)
    t2 = zero.step([], 1000)
    assert t2.action == KSWAPD and t2.kills == () and t2.blocked_reason is None
    assert (t2.sys_psi_some_avg10, t2.sys_psi_full_avg10) == (6.4, 0.0)

    # 步级明细（timeout 2000）：三步都 blocked(kill_timeout)，步 3 连续 direct 2 次把 full 推到 12.0
    slow = MemcgGlobalLink(
        _ci_groups(), _ci_members(), config=_ci_config(), link=_ci_link(kill_timeout_ms=2000), free_kb=200
    )
    u0 = slow.step([MemcgCharge(103, anon_kb=200)], 0)
    assert [k.pid for k in u0.kills] == [101]
    assert u0.blocked_reason == "kill_timeout" and u0.under_min_kb == 100
    assert (u0.sys_psi_some_avg10, u0.sys_psi_full_avg10) == (6.0, 0.0)
    u1 = slow.step([], 500)
    assert u1.kills == () and u1.blocked_reason == "kill_timeout" and u1.under_min_kb == 100
    assert (u1.sys_psi_some_avg10, u1.sys_psi_full_avg10) == (21.0, 0.0)
    u2 = slow.step([], 1000)
    assert u2.kills == () and u2.blocked_reason == "kill_timeout" and u2.under_min_kb == 100
    assert (u2.sys_psi_some_avg10, u2.sys_psi_full_avg10) == (36.0, 12.0)
    assert slow.summary()["lmkd_blocked_reason_counts"] == {"kill_timeout": 3}


# ---------------------------------------------------------------------------
# 走查 CP：min_adj × kill_timeout_ms 2×2 网格 + 查询层
# ---------------------------------------------------------------------------


def test_walkthrough_cp_mixed_grid_queries():
    res = _run(
        {
            "link.lmkd.min_adj": [800, 850],
            "link.lmkd.kill_timeout_ms": [0, 1000],
        }
    )
    assert res.axis_names == ("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms")
    assert len(res) == 4
    assert [p.params for p in res.points] == [
        {"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 0},
        {"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000},
        {"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 0},
        {"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000},
    ]
    p0, p1, p2, p3 = res.points

    # 点 0 (800, 0)：同一步连杀补满 → 无 blocked / 无缺口；点 1 (800, 1000) = 7.29 CI；
    # 点 2 (850, 0)：只杀 v1，之后无冷却但没候选 → 3 步 no_victim；点 3 (850, 1000)：步 1/2 kill_timeout、步 3 no_victim
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [0, 2, 0, 2]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 3, 1]
    assert res.values("under_min_steps") == [0, 2, 3, 3]
    assert res.values("under_min_peak_kb") == [0, 100, 100, 100]
    assert res.values("free_kb") == [200, 200, 100, 100]
    assert res.values("free_floor_kb") == [200, 100, 100, 100]
    assert res.values("sys_psi_some_avg10") == [6.4, 14.4, 36.0, 36.0]
    assert res.values("sys_psi_full_avg10") == [0.0, 4.8, 12.0, 12.0]
    assert res.values("sys_psi_peak_some_avg10") == [15.0, 36.0, 36.0, 36.0]
    assert res.values("sys_psi_peak_full_avg10") == [0.0, 12.0, 12.0, 12.0]
    assert res.values("group.app.usage_kb") == [200, 200, 300, 300]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]

    assert p2.summary["lmkd_blocked_reason_counts.kill_timeout"] == 0
    assert p2.summary["lmkd_blocked_reason_counts.no_victim"] == 3
    assert p3.summary["lmkd_blocked_reason_counts.kill_timeout"] == 2
    assert p3.summary["lmkd_blocked_reason_counts.no_victim"] == 1
    assert p2.under_min_steps == (1, 2, 3) and p3.under_min_steps == (1, 2, 3)

    # 单轴主效应
    assert res.marginal("link.lmkd.min_adj", "lmkd_kills") == {800: 2.0, 850: 1.0}
    assert res.marginal("link.lmkd.kill_timeout_ms", "lmkd_kills") == {0: 1.5, 1000: 1.5}
    assert res.marginal("link.lmkd.min_adj", "under_min_steps") == {800: 1.0, 850: 3.0}
    assert res.marginal("link.lmkd.kill_timeout_ms", "under_min_steps") == {0: 1.5, 1000: 2.5}
    assert res.marginal("link.lmkd.min_adj", "sys_psi_some_avg10") == {800: 10.4, 850: 36.0}
    assert res.marginal("link.lmkd.kill_timeout_ms", "sys_psi_some_avg10") == {0: 21.2, 1000: 25.2}

    # 两轴交互表 / 通用 N 轴交叉表
    assert res.pivot("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms", "lmkd_blocked_steps") == {
        (800, 0): 0.0,
        (800, 1000): 2.0,
        (850, 0): 3.0,
        (850, 1000): 3.0,
    }
    assert res.pivot(
        "link.lmkd.min_adj", "link.lmkd.kill_timeout_ms", "lmkd_blocked_reason_counts.kill_timeout"
    ) == {
        (800, 0): 0.0,
        (800, 1000): 2.0,
        (850, 0): 0.0,
        (850, 1000): 2.0,
    }
    assert res.pivot_n(
        ["link.lmkd.min_adj", "link.lmkd.kill_timeout_ms"], "lmkd_kills"
    ) == {
        (800, 0): 2.0,
        (800, 1000): 2.0,
        (850, 0): 1.0,
        (850, 1000): 1.0,
    }

    # 帕累托：点 1 被点 0 支配；点 3 与点 2 指标向量相同只留先出现的点 2；点 0 与点 2 互不支配
    front = res.pareto(
        [
            "lmkd_kills",
            "lmkd_blocked_steps",
            "under_min_steps",
            "sys_psi_some_avg10",
            "sys_psi_peak_some_avg10",
        ]
    )
    assert front == [p0, p2]

    # 加权评分：blocked 归一化 [0, 2/3, 1, 1]，kill_timeout 归一化 [0, 1, 0, 1]
    ranked = res.score(
        {
            "lmkd_blocked_steps": 1.0,
            "lmkd_blocked_reason_counts.kill_timeout": 1.0,
        }
    )
    assert ranked == [(p0, 0.0), (p2, 1.0), (p1, 1.666667), (p3, 2.0)]

    # find：给全两轴唯一命中；只给一轴报「匹配到 2 个点，请补全其余轴」
    assert res.find({"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000}) is p3
    with pytest.raises(ValueError) as exc:
        res.find({"link.lmkd.min_adj": 850})
    assert "匹配到 2 个点，请补全其余轴: link.lmkd.kill_timeout_ms" in str(exc.value)

    # rows：每行 = 规范轴名取值 + 指定指标
    rows = res.rows(["lmkd_kills", "under_min_steps"])
    assert len(rows) == 4
    assert rows[0] == {
        "link.lmkd.min_adj": 800,
        "link.lmkd.kill_timeout_ms": 0,
        "lmkd_kills": 2,
        "under_min_steps": 0,
    }
    assert rows[3] == {
        "link.lmkd.min_adj": 850,
        "link.lmkd.kill_timeout_ms": 1000,
        "lmkd_kills": 1,
        "under_min_steps": 3,
    }


# ---------------------------------------------------------------------------
# 走查 CQ：扁平化的固定两列 reason 计数、lmkd=None 零值基线、基准 lmkd 透传到非 lmkd 轴
# ---------------------------------------------------------------------------


def test_walkthrough_cq_flatten_and_lmkd_none_defaults():
    # (a) 直接跑 CI 底座：summary 里是原字典 / 原列表，扁平化后是标量列且不含字典 / 列表键
    link = MemcgGlobalLink(
        _ci_groups(), _ci_members(), config=_ci_config(), link=_ci_link(), free_kb=200
    )
    for ts, charges in _ci_steps():
        link.step(charges, ts)
    sm = link.summary()
    assert sm["lmkd_kills"] == 2 and sm["lmkd_blocked_steps"] == 2
    assert sm["lmkd_blocked_reason_counts"] == {"kill_timeout": 2}
    assert sm["lmkd_killed_pids"] == [101, 102]

    flat = flatten_global_link_summary(sm)
    assert flat["lmkd_kills"] == 2
    assert flat["lmkd_blocked_steps"] == 2
    assert flat["lmkd_blocked_reason_counts.kill_timeout"] == 2
    assert flat["lmkd_blocked_reason_counts.no_victim"] == 0
    assert "lmkd_blocked_reason_counts" not in flat
    assert "lmkd_killed_pids" not in flat
    # 旧键口径不变
    assert flat["under_min_steps"] == 2
    assert (flat["sys_psi_some_avg10"], flat["sys_psi_full_avg10"]) == (14.4, 4.8)
    assert flat["free_kb"] == 200 and flat["group.app.usage_kb"] == 200

    # 未知原因也摊成列（不吞数据）
    weird = dict(sm)
    weird["lmkd_blocked_reason_counts"] = {"kill_timeout": 1, "oom_group": 2}
    flat_weird = flatten_global_link_summary(weird)
    assert flat_weird["lmkd_blocked_reason_counts.kill_timeout"] == 1
    assert flat_weird["lmkd_blocked_reason_counts.no_victim"] == 0
    assert flat_weird["lmkd_blocked_reason_counts.oom_group"] == 2

    # (b) 基准 lmkd=None（默认 link 只配水位）：网格照旧不杀进程，四个 LMKD 指标全 0
    res_none = run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.low_kb": [500]},
        config=_ci_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=200,
    )
    assert len(res_none) == 1
    p_none = res_none.points[0]
    for key in (
        "lmkd_kills",
        "lmkd_blocked_steps",
        "lmkd_blocked_reason_counts.kill_timeout",
        "lmkd_blocked_reason_counts.no_victim",
    ):
        assert p_none.summary[key] == 0
    # 无 LMKD 时 free 一直 0：3 步连续 direct → some 15 / 30 / 45，full 第 2 步起 +12 → 24
    assert res_none.values("under_min_steps") == [3]
    assert res_none.values("under_min_peak_kb") == [200]
    assert res_none.values("free_kb") == [0]
    assert res_none.values("sys_psi_some_avg10") == [45.0]
    assert res_none.values("sys_psi_full_avg10") == [24.0]
    assert res_none.values("group.app.usage_kb") == [400]

    # (c) 基准 lmkd 配好（CI）：扫别的轴也带着 LMKD 兜底口径进扁平化指标
    res_lmkd = _run({"link.low_kb": [500]})
    assert res_lmkd.axis_names == ("link.low_kb",)
    assert res_lmkd.values("lmkd_kills") == [2]
    assert res_lmkd.values("lmkd_blocked_steps") == [2]
    assert res_lmkd.values("lmkd_blocked_reason_counts.kill_timeout") == [2]
    assert res_lmkd.values("lmkd_blocked_reason_counts.no_victim") == [0]
    assert res_lmkd.values("under_min_steps") == [2]
    assert res_lmkd.values("sys_psi_some_avg10") == [14.4]


# ---------------------------------------------------------------------------
# 走查 CR：网格非法组合 / LinkLmkdConfig 校验 / max_points / min_adj 边界合法值
# ---------------------------------------------------------------------------


def _grid_raises(axes, *, link, max_points=256):
    with pytest.raises(ValueError) as exc:
        run_memcg_global_grid(
            _ci_groups(),
            _ci_members,
            _ci_steps(),
            axes,
            config=_ci_config(),
            link=link,
            free_kb=200,
            max_points=max_points,
        )
    return exc.value


def test_walkthrough_cr_grid_validation_and_guards():
    # 基准 lmkd=None：包装成「参数组合 {...} 非法: ...」，__cause__ 是原始 ValueError
    err = _grid_raises(
        {"link.lmkd.min_adj": [900]},
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
    )
    assert str(err) == (
        "参数组合 {link.lmkd.min_adj=900} 非法: link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）"
    )
    assert isinstance(err.__cause__, ValueError)
    assert str(err.__cause__) == "link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）"

    # 基准 lmkd 已配（min_adj 800 / timeout 1000）：三条轴的非法取值逐个被 validate_link_lmkd_config 拦截
    base = _ci_link()
    for value in (-1, 1001):
        err = _grid_raises({"link.lmkd.min_adj": [value]}, link=base)
        assert str(err) == (
            f"参数组合 {{link.lmkd.min_adj={value}}} 非法: min_adj 必须在 [0, 1000] 之间"
        )
        assert isinstance(err.__cause__, ValueError)
    err = _grid_raises({"link.lmkd.kill_timeout_ms": [-1]}, link=base)
    assert str(err) == "参数组合 {link.lmkd.kill_timeout_ms=-1} 非法: kill_timeout_ms 不能为负"
    err = _grid_raises({"link.lmkd.kill_heaviest": [1]}, link=base)
    assert str(err) == "参数组合 {link.lmkd.kill_heaviest=1} 非法: kill_heaviest 必须是 bool"

    # max_points 上限：3 × 2 = 6 点 > 2
    err = _grid_raises(
        {"link.lmkd.min_adj": [500, 600, 700], "link.lmkd.kill_timeout_ms": [0, 100]},
        link=base,
        max_points=2,
    )
    assert str(err) == "参数网格共 6 个点，超过 max_points=2"

    # min_adj 边界合法值 0 / 1000：
    #   0 → 与 800 同口径杀 v1 / v2（先比 adj，top 的 rss 再大也排在后面），some 14.4 / full 4.8；
    #   1000 → 没有 adj >= 1000 的成员：3 步全 no_victim、1 杀都没有，free 0、some 45.0 / full 24.0
    res = _run({"link.lmkd.min_adj": [0, 1000]}, link=base)
    assert res.values("lmkd_kills") == [2, 0]
    assert res.values("lmkd_blocked_steps") == [2, 3]
    assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [2, 0]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 3]
    assert res.values("under_min_steps") == [2, 3]
    assert res.values("free_kb") == [200, 0]
    assert res.values("sys_psi_some_avg10") == [14.4, 45.0]
    assert res.values("sys_psi_full_avg10") == [4.8, 24.0]
    assert res.values("group.app.usage_kb") == [200, 400]
    assert res.points[1].summary["lmkd_blocked_reason_counts.no_victim"] == 3
