"""整机联动 what-if 的 zram / 可压缩性轴（knowledge/04 第 4.12 节，7.27）。

覆盖：`link.zram_compress.<ZramCompressConfig 字段>`（6 字段，要求基准 `link.zram_compress` 非 None）与
`group.<组名>.compressibility` 两条新轴（`parse_global_axis` / `canonical_global_axis_name` / `apply_global_axes`，
含 frozen replace 不改原对象与校验报错）、走查 BU（BN 底座上 `link.zram_compress.some_per_compress_ms` [0.0, 2.0, 4.0]：
耗时 2.25 ms 不变、some 反馈 2.0 / 6.5 / 11.0）、走查 BV（BN 底座上 `group.fg.compressibility` [0.25, 0.5, 1.0]：
free 350 / 400 / 500、zram 250 / 200 / 99、ms 2.625 / 2.25 / 1.495、some 12.5 / 11.0 / 7.98）、
走查 BW（`compress_ms_per_mb` [0.0, 5.12] × `incompressible_ms_per_mb` [10.24, 20.48] 2×2：线性系数只改账本不改回收）、
走查 BX（`link.zram_compress.some_per_compress_ms` [0.0, 4.0] × `group.fg.compressibility` [0.5, 1.0] 混合 2×2：
marginal / pivot / pivot_n / pareto / score / find / rows）、走查 BY（`order` / `decompress_ms_per_mb` /
`copy_ms_per_mb` 三条整机层惰性轴：指标逐点相同）、走查 BZ（网格校验：非法 order / 负系数 / 非法 compressibility /
基准 link 未配 zram_compress 扫 zram 轴 / 未配 zram_compress 时 compressibility 轴纯空转）、
走查 CA（`memcg_global_cost_benefit` 默认 `PARETO_METRICS` 6 键含非线性两键 → BS 底座上默认 `pareto()` 仍只留 low 400）。

数值全部由 `memcg.py` + `memcg_global.py` + `zram_compress.py` 的确定性规则手算，不依赖 pytest 以外任何库。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_global import GlobalLinkConfig
from sysperf.memcg_global_cost_benefit import (
    PARETO_METRICS,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import (
    GLOBAL_GROUP_FIELDS,
    LINK_AXIS_FIELDS,
    ZRAM_COMPRESS_FIELDS,
    apply_global_axes,
    canonical_global_axis_name,
    parse_global_axis,
    run_memcg_global_grid,
)
from sysperf.zram_compress import ZramCompressConfig


# ---------------------------------------------------------------------------
# 公共场景与配置（与走查 BN ~ BT 同底座）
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


def _groups():
    """BN 底座：bg（memory.low 600 保护）/ fg（c = 0.5）。"""
    return [
        MemcgGroupConfig("bg", low_kb=600),
        MemcgGroupConfig("fg", compressibility=0.5),
    ]


def _groups_default_c():
    """fg 不写 compressibility（默认 1.0），留给 `group.fg.compressibility` 轴扫。"""
    return [MemcgGroupConfig("bg", low_kb=600), MemcgGroupConfig("fg")]


def _members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def _config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0)


# charge 到 fg_app：fg 用量 900（可换出只有 fg_cached 300）、bg 600 受 low 600 保护、free 800 → 300 → KSWAPD
STEPS = [(0, [MemcgCharge(302, anon_kb=500)])]


def _link():
    return GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc())


def _rounded(mapping):
    """主效应 / 交叉表是算术均值（`sum / n`），浮点末位可能差 1 ulp，断言前统一 round 到 6 位。"""
    return {k: round(v, 6) for k, v in mapping.items()}


# ---------------------------------------------------------------------------
# 轴解析 / 规范名 / 校验
# ---------------------------------------------------------------------------


def test_parse_global_axis_zram_compress_and_compressibility_fields():
    """7.27 新轴：`link.zram_compress.<6 字段>` 归 `("zram_compress", "", field)`，`group.<组>.compressibility` 归组轴。"""
    assert LINK_AXIS_FIELDS == {
        "min_kb",
        "low_kb",
        "protect_low",
        "compress_ms_per_mb",
        "swap_cost_some_per_mb",
    }
    assert ZRAM_COMPRESS_FIELDS == {
        "compress_ms_per_mb",
        "incompressible_ms_per_mb",
        "decompress_ms_per_mb",
        "copy_ms_per_mb",
        "order",
        "some_per_compress_ms",
    }
    assert GLOBAL_GROUP_FIELDS == {"low_kb", "compressibility"}
    for field in sorted(ZRAM_COMPRESS_FIELDS):
        name = f"link.zram_compress.{field}"
        assert parse_global_axis(name) == ("zram_compress", "", field)
        assert canonical_global_axis_name(name) == name
    assert parse_global_axis("group.fg.compressibility") == ("group", "fg", "compressibility")
    assert canonical_global_axis_name("group.fg.compressibility") == "group.fg.compressibility"
    assert parse_global_axis("group.fg.low_kb") == ("group", "fg", "low_kb")
    assert canonical_global_axis_name("group.bg.compressibility") == "group.bg.compressibility"

    # 未知的 ZramCompressConfig 字段 / 只写前缀不带字段 / 把嵌套配置当直接轴
    with pytest.raises(ValueError, match="未知的 ZramCompressConfig 轴字段"):
        parse_global_axis("link.zram_compress.bogus")
    with pytest.raises(ValueError, match="未知的 ZramCompressConfig 轴字段"):
        parse_global_axis("link.zram_compress.")
    with pytest.raises(ValueError, match="未知的 GlobalLinkConfig 轴字段"):
        parse_global_axis("link.zram_compress")
    with pytest.raises(ValueError, match="未知的组轴"):
        parse_global_axis("group.bg.high_kb")
    with pytest.raises(ValueError, match="未知的组轴"):
        parse_global_axis("group.fg.max_kb")


def test_apply_global_axes_zram_compress_and_compressibility():
    """`apply_global_axes`：嵌套 zram 配置用 replace 派生（原对象不动、未改字段保留），非法值构造期即报错。"""
    groups = [
        MemcgGroupConfig("bg", low_kb=600),
        MemcgGroupConfig("fg", compressibility=0.5),
    ]
    link = _link()

    g2, l2 = apply_global_axes(
        groups,
        link,
        {
            "link.zram_compress.some_per_compress_ms": 0.0,
            "group.fg.compressibility": 0.25,
        },
    )
    assert [g.compressibility for g in g2] == [1.0, 0.25]
    assert (g2[0].low_kb, g2[0].name) == (600, "bg")
    assert (g2[1].low_kb, g2[1].name) == (0, "fg")
    assert l2.zram_compress == _zc(some_per_compress_ms=0.0)
    assert (
        l2.zram_compress.compress_ms_per_mb,
        l2.zram_compress.incompressible_ms_per_mb,
        l2.zram_compress.decompress_ms_per_mb,
        l2.zram_compress.copy_ms_per_mb,
        l2.zram_compress.order,
    ) == (5.12, 10.24, 5.12, 0.512, "adj")
    assert (l2.min_kb, l2.low_kb, l2.protect_low) == (200, 500, True)
    # 原对象（frozen）不被修改
    assert link.zram_compress == _zc()
    assert groups[1].compressibility == 0.5

    _, l3 = apply_global_axes(groups, link, {"link.zram_compress.order": "cost"})
    assert l3.zram_compress == _zc(order="cost")
    assert l3.zram_compress.some_per_compress_ms == 4.0

    # 基准 link 未配置 zram_compress：compressibility 轴仍可替换（只是回放时空转），link.zram_compress.* 轴直接报错
    plain = GlobalLinkConfig(min_kb=200, low_kb=500)
    g4, l4 = apply_global_axes(groups, plain, {"group.fg.compressibility": 0.25})
    assert [g.compressibility for g in g4] == [1.0, 0.25]
    assert l4.zram_compress is None
    with pytest.raises(ValueError, match="需要 base link 已配置 zram_compress"):
        apply_global_axes(groups, plain, {"link.zram_compress.some_per_compress_ms": 2.0})

    # 非法取值：replace 触发 ZramCompressConfig 校验 / MemcgGroupConfig.__post_init__ 校验
    with pytest.raises(ValueError, match="order 必须是 'adj' 或 'cost' 之一"):
        apply_global_axes(groups, link, {"link.zram_compress.order": "bad"})
    with pytest.raises(ValueError, match="compress_ms_per_mb 不能为负"):
        apply_global_axes(groups, link, {"link.zram_compress.compress_ms_per_mb": -1.0})
    with pytest.raises(ValueError, match="incompressible_ms_per_mb 不能为负"):
        apply_global_axes(groups, link, {"link.zram_compress.incompressible_ms_per_mb": float("nan")})
    with pytest.raises(ValueError, match="decompress_ms_per_mb 不能为负"):
        apply_global_axes(groups, link, {"link.zram_compress.decompress_ms_per_mb": -0.1})
    with pytest.raises(ValueError, match="copy_ms_per_mb 不能为负"):
        apply_global_axes(groups, link, {"link.zram_compress.copy_ms_per_mb": -0.1})
    with pytest.raises(ValueError, match="some_per_compress_ms 不能为负"):
        apply_global_axes(groups, link, {"link.zram_compress.some_per_compress_ms": -0.5})
    with pytest.raises(ValueError, match="some_per_compress_ms 不能为负"):
        apply_global_axes(groups, link, {"link.zram_compress.some_per_compress_ms": float("nan")})
    with pytest.raises(ValueError, match=r"compressibility 必须在 \(0, 1\] 内"):
        apply_global_axes(groups, link, {"group.fg.compressibility": 0.0})
    with pytest.raises(ValueError, match=r"compressibility 必须在 \(0, 1\] 内"):
        apply_global_axes(groups, link, {"group.fg.compressibility": 1.5})
    with pytest.raises(ValueError, match="未知的组"):
        apply_global_axes(groups, link, {"group.nope.compressibility": 0.5})


# ---------------------------------------------------------------------------
# 走查 BU：link.zram_compress.some_per_compress_ms 轴（只改 some 反馈，不改回收）
# ---------------------------------------------------------------------------


def test_walkthrough_bu_some_per_compress_axis_on_bn():
    """走查 BU：BN 底座（fg c=0.5，换出 300 → 压缩 2.25 ms），`some_per_compress_ms` [0.0, 2.0, 4.0]：
    非线性耗时恒 2.25 ms，some 代价 0.0 / 4.5 / 9.0，整机 some 2.0 / 6.5 / 11.0（回收与 zram 峰值逐点相同）。"""
    res = run_memcg_global_grid(
        _groups(),
        _members,
        STEPS,
        {"link.zram_compress.some_per_compress_ms": [0.0, 2.0, 4.0]},
        config=_config(),
        link=_link(),
        free_kb=800,
    )
    assert len(res) == 3
    assert res.axis_names == ("link.zram_compress.some_per_compress_ms",)
    assert res.axis_values == {"link.zram_compress.some_per_compress_ms": (0.0, 2.0, 4.0)}
    assert res.values("global_zram_compress_ms") == [2.25, 2.25, 2.25]
    assert res.values("global_zram_compress_cost_some") == [0.0, 4.5, 9.0]
    assert res.values("sys_psi_some_avg10") == [2.0, 6.5, 11.0]
    assert res.values("sys_psi_peak_some_avg10") == [2.0, 6.5, 11.0]
    assert res.values("sys_psi_full_avg10") == [0.0, 0.0, 0.0]
    assert res.values("global_swapped_kb") == [300, 300, 300]
    assert res.values("free_kb") == [400, 400, 400]
    assert res.values("free_floor_kb") == [400, 400, 400]
    assert res.values("zram_peak_kb") == [200, 200, 200]
    # 线性两本账仍是 0.0（BN 底座只配了 zram_compress）
    assert res.values("global_compress_ms") == [0.0, 0.0, 0.0]
    assert res.values("global_swap_cost_some") == [0.0, 0.0, 0.0]

    assert _rounded(
        res.marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10")
    ) == {0.0: 2.0, 2.0: 6.5, 4.0: 11.0}
    assert _rounded(
        res.marginal("link.zram_compress.some_per_compress_ms", "global_zram_compress_ms")
    ) == {0.0: 2.25, 2.0: 2.25, 4.0: 2.25}
    assert res.best("sys_psi_peak_some_avg10") == res.points[0]
    assert res.pareto(("sys_psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",)) == [
        res.points[0]
    ]
    p = res.find({"link.zram_compress.some_per_compress_ms": 2.0})
    assert (
        p.summary["global_zram_compress_ms"],
        p.summary["global_zram_compress_cost_some"],
        p.summary["sys_psi_some_avg10"],
        p.summary["free_kb"],
    ) == (2.25, 4.5, 6.5, 400)


# ---------------------------------------------------------------------------
# 走查 BV：group.fg.compressibility 轴（有效压缩比 → 换出效率 → 水位 / 峰值 / 耗时 / some）
# ---------------------------------------------------------------------------


def test_walkthrough_bv_group_compressibility_axis_on_bn():
    """走查 BV：fg 默认 c=1.0 的 BN 底座上扫 `group.fg.compressibility` [0.25, 0.5, 1.0]：
    r_eff = 3/(3 − 2c) → 1.2 / 1.5 / 3.0；c=0.25 时 x_need 1195 但 fg_cached 只有 300 → 换 300 只补到 free 350（< low 500）；
    c=0.5 → free 400 / zram 200 / 2.25 ms → some 11.0；c=1.0 → 299 / 500 / 99 / 1.495 ms → 7.98。"""
    res = run_memcg_global_grid(
        _groups_default_c(),
        _members,
        STEPS,
        {"group.fg.compressibility": [0.25, 0.5, 1.0]},
        config=_config(),
        link=_link(),
        free_kb=800,
    )
    assert len(res) == 3
    assert res.axis_names == ("group.fg.compressibility",)
    assert res.values("global_swapped_kb") == [300, 300, 299]
    assert res.values("free_kb") == [350, 400, 500]
    assert res.values("free_floor_kb") == [350, 400, 500]
    assert res.values("zram_used_kb") == [250, 200, 99]
    assert res.values("zram_peak_kb") == [250, 200, 99]
    assert res.values("global_zram_compress_ms") == [2.625, 2.25, 1.495]
    assert res.values("global_zram_compress_cost_some") == [10.5, 9.0, 5.98]
    assert res.values("sys_psi_some_avg10") == [12.5, 11.0, 7.98]
    assert res.values("sys_psi_peak_some_avg10") == [12.5, 11.0, 7.98]
    assert res.values("sys_psi_full_avg10") == [0.0, 0.0, 0.0]
    assert res.values("under_min_peak_kb") == [0, 0, 0]
    assert res.values("global_donor_steps.fg") == [1, 1, 1]
    assert res.values("global_donor_steps.bg") == [0, 0, 0]
    assert res.values("protected_steps_total") == [1, 1, 1]

    assert _rounded(res.marginal("group.fg.compressibility", "free_floor_kb")) == {
        0.25: 350.0,
        0.5: 400.0,
        1.0: 500.0,
    }
    assert _rounded(res.marginal("group.fg.compressibility", "global_zram_compress_ms")) == {
        0.25: 2.625,
        0.5: 2.25,
        1.0: 1.495,
    }
    assert res.best("free_floor_kb", minimize=False) == res.points[2]
    assert res.pareto(("global_zram_compress_ms", "free_floor_kb"), maximize=("free_floor_kb",)) == [
        res.points[2]
    ]
    assert res.pareto(("zram_peak_kb",)) == [res.points[2]]

    # c=0.25：x_need 1195（1195 − int(1195/1.2) = 200）> fg 可换出 300 → 换出受成员上限截断，free 只到 350
    p0 = res.points[0]
    assert p0.params == {"group.fg.compressibility": 0.25}
    assert (p0.summary["free_kb"], p0.summary["zram_used_kb"], p0.summary["global_swapped_kb"]) == (
        350,
        250,
        300,
    )
    assert (p0.summary["global_zram_compress_ms"], p0.summary["global_zram_compress_cost_some"]) == (
        2.625,
        10.5,
    )
    # 整机换出后 fg 用量 900 − 300 = 600（summary 口径；step.groups 是回收前快照，见 4.11.2）
    assert p0.summary["group.fg.usage_kb"] == 600
    assert p0.summary["group.bg.usage_kb"] == 600
    # c=1.0 与 BN 对照一致：299 / 99 / 1.495 / 5.98
    assert res.points[2].summary["group.fg.usage_kb"] == 601


# ---------------------------------------------------------------------------
# 走查 BW：compress_ms_per_mb × incompressible_ms_per_mb 2×2（只改账本，不改回收）
# ---------------------------------------------------------------------------


def test_walkthrough_bw_compress_and_incompressible_cost_axes_2x2():
    """走查 BW：BN 底座（fg c=0.5，换出 300 固定），扫 `link.zram_compress.compress_ms_per_mb` [0.0, 5.12] ×
    `link.zram_compress.incompressible_ms_per_mb` [10.24, 20.48]：耗时 (150b + 150h)/1024 →
    1.5 / 3.0 / 2.25 / 3.75 ms，some 代价 6.0 / 12.0 / 9.0 / 15.0，整机 some 8.0 / 14.0 / 11.0 / 17.0；
    四个点的 swapped / free_floor / zram_peak 完全相同。
    """
    res = run_memcg_global_grid(
        _groups(),
        _members,
        STEPS,
        {
            "link.zram_compress.compress_ms_per_mb": [0.0, 5.12],
            "link.zram_compress.incompressible_ms_per_mb": [10.24, 20.48],
        },
        config=_config(),
        link=_link(),
        free_kb=800,
    )
    assert len(res) == 4
    assert res.axis_names == (
        "link.zram_compress.compress_ms_per_mb",
        "link.zram_compress.incompressible_ms_per_mb",
    )
    assert res.values("global_zram_compress_ms") == [1.5, 3.0, 2.25, 3.75]
    assert res.values("global_zram_compress_cost_some") == [6.0, 12.0, 9.0, 15.0]
    assert res.values("sys_psi_some_avg10") == [8.0, 14.0, 11.0, 17.0]
    assert res.values("sys_psi_peak_some_avg10") == [8.0, 14.0, 11.0, 17.0]
    assert res.values("global_swapped_kb") == [300, 300, 300, 300]
    assert res.values("free_floor_kb") == [400, 400, 400, 400]
    assert res.values("zram_peak_kb") == [200, 200, 200, 200]
    assert res.values("under_min_peak_kb") == [0, 0, 0, 0]

    assert _rounded(
        res.marginal("link.zram_compress.compress_ms_per_mb", "sys_psi_some_avg10")
    ) == {0.0: 11.0, 5.12: 14.0}
    assert _rounded(
        res.marginal("link.zram_compress.incompressible_ms_per_mb", "sys_psi_some_avg10")
    ) == {10.24: 9.5, 20.48: 15.5}
    assert res.pivot(
        "link.zram_compress.compress_ms_per_mb",
        "link.zram_compress.incompressible_ms_per_mb",
        "global_zram_compress_cost_some",
    ) == {
        (0.0, 10.24): 6.0,
        (0.0, 20.48): 12.0,
        (5.12, 10.24): 9.0,
        (5.12, 20.48): 15.0,
    }
    # pivot_n 键列顺序按 axes 给定顺序（先 incompressible 后 compress）
    assert res.pivot_n(
        [
            "link.zram_compress.incompressible_ms_per_mb",
            "link.zram_compress.compress_ms_per_mb",
        ],
        "sys_psi_peak_some_avg10",
    ) == {
        (10.24, 0.0): 8.0,
        (10.24, 5.12): 11.0,
        (20.48, 0.0): 14.0,
        (20.48, 5.12): 17.0,
    }
    assert res.pareto(("global_zram_compress_ms", "global_swapped_kb")) == [res.points[0]]
    assert res.best("sys_psi_some_avg10") == res.points[0]
    assert res.rows(("zram_peak_kb",))[3] == {
        "link.zram_compress.compress_ms_per_mb": 5.12,
        "link.zram_compress.incompressible_ms_per_mb": 20.48,
        "zram_peak_kb": 200,
    }


# ---------------------------------------------------------------------------
# 走查 BX：link.zram_compress.some_per_compress_ms × group.fg.compressibility 混合 2×2
# ---------------------------------------------------------------------------


def test_walkthrough_bx_mixed_some_and_compressibility_grid():
    """走查 BX：BN 底座的 fg 默认 c=1.0，扫 `some_per_compress_ms` [0.0, 4.0] × `group.fg.compressibility` [0.5, 1.0]：
    4 点 (k, c) = (0.0,0.5)(0.0,1.0)(4.0,0.5)(4.0,1.0) → some 2.0 / 2.0 / 11.0 / 7.98，free_floor 400 / 500 / 400 / 500，
    zram_peak 200 / 99 / 200 / 99；展示 marginal / pivot / pivot_n / pareto / score / find / rows。"""
    res = run_memcg_global_grid(
        _groups_default_c(),
        _members,
        STEPS,
        {
            "link.zram_compress.some_per_compress_ms": [0.0, 4.0],
            "group.fg.compressibility": [0.5, 1.0],
        },
        config=_config(),
        link=_link(),
        free_kb=800,
    )
    assert len(res) == 4
    assert res.axis_names == (
        "link.zram_compress.some_per_compress_ms",
        "group.fg.compressibility",
    )
    assert res.values("global_zram_compress_ms") == [2.25, 1.495, 2.25, 1.495]
    assert res.values("global_zram_compress_cost_some") == [0.0, 0.0, 9.0, 5.98]
    assert res.values("sys_psi_some_avg10") == [2.0, 2.0, 11.0, 7.98]
    assert res.values("sys_psi_peak_some_avg10") == [2.0, 2.0, 11.0, 7.98]
    assert res.values("free_floor_kb") == [400, 500, 400, 500]
    assert res.values("zram_peak_kb") == [200, 99, 200, 99]
    assert res.values("global_swapped_kb") == [300, 299, 300, 299]

    assert _rounded(res.marginal("group.fg.compressibility", "sys_psi_some_avg10")) == {
        0.5: 6.5,
        1.0: 4.99,
    }
    assert _rounded(
        res.marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10")
    ) == {0.0: 2.0, 4.0: 9.49}
    assert res.pivot(
        "link.zram_compress.some_per_compress_ms",
        "group.fg.compressibility",
        "sys_psi_some_avg10",
    ) == {
        (0.0, 0.5): 2.0,
        (0.0, 1.0): 2.0,
        (4.0, 0.5): 11.0,
        (4.0, 1.0): 7.98,
    }
    assert res.pivot_n(["group.fg.compressibility"], "global_zram_compress_ms") == {
        (0.5,): 2.25,
        (1.0,): 1.495,
    }
    # 前沿：k=0 的 c=1.0 点 (2.0, 99) 支配其余三点（some 与 zram 峰值同时更小或相等）
    assert res.pareto(("sys_psi_peak_some_avg10", "zram_peak_kb")) == [res.points[1]]
    # 评分：只看 some（min 2.0 / max 11.0 → span 9.0）：0.0 / 0.0 / 1.0 / round(5.98/9, 6) = 0.664444
    ranked = res.score({"sys_psi_some_avg10": 1.0})
    assert [s for _, s in ranked] == [0.0, 0.0, 0.664444, 1.0]
    assert [
        (
            p.params["link.zram_compress.some_per_compress_ms"],
            p.params["group.fg.compressibility"],
        )
        for p, _ in ranked
    ] == [(0.0, 0.5), (0.0, 1.0), (4.0, 1.0), (4.0, 0.5)]

    with pytest.raises(ValueError, match="请补全其余轴: link.zram_compress.some_per_compress_ms"):
        res.find({"group.fg.compressibility": 1.0})
    p = res.find(
        {
            "group.fg.compressibility": 1.0,
            "link.zram_compress.some_per_compress_ms": 4.0,
        }
    )
    assert (
        p.summary["global_zram_compress_cost_some"],
        p.summary["sys_psi_some_avg10"],
        p.summary["free_floor_kb"],
    ) == (5.98, 7.98, 500)
    assert res.rows(("global_zram_compress_ms", "zram_peak_kb"))[2] == {
        "link.zram_compress.some_per_compress_ms": 4.0,
        "group.fg.compressibility": 0.5,
        "global_zram_compress_ms": 2.25,
        "zram_peak_kb": 200,
    }


# ---------------------------------------------------------------------------
# 走查 BY：order / decompress_ms_per_mb / copy_ms_per_mb 三条整机层惰性轴
# ---------------------------------------------------------------------------


def test_walkthrough_by_inert_zram_axes_decompress_copy_order():
    """走查 BY：整机回收没有换入模型，压完即写回（不走 `decompress_ms_per_mb` / `copy_ms_per_mb`），`order` 也不生效
    （供体顺序仍是 `(−excess, 组配置顺序)`、组内成员 `(−oom_score_adj, pid)`）——三条轴的取值变化都不改任何指标。"""
    res_order = run_memcg_global_grid(
        _groups(),
        _members,
        STEPS,
        {"link.zram_compress.order": ["adj", "cost"]},
        config=_config(),
        link=_link(),
        free_kb=800,
    )
    assert res_order.axis_values == {"link.zram_compress.order": ("adj", "cost")}
    assert res_order.values("global_zram_compress_ms") == [2.25, 2.25]
    assert res_order.values("global_zram_compress_cost_some") == [9.0, 9.0]
    assert res_order.values("sys_psi_some_avg10") == [11.0, 11.0]
    assert res_order.values("global_swapped_kb") == [300, 300]
    assert res_order.values("free_floor_kb") == [400, 400]
    assert res_order.values("zram_peak_kb") == [200, 200]

    res_dc = run_memcg_global_grid(
        _groups(),
        _members,
        STEPS,
        {
            "link.zram_compress.decompress_ms_per_mb": [0.0, 5.12],
            "link.zram_compress.copy_ms_per_mb": [0.0, 0.512],
        },
        config=_config(),
        link=_link(),
        free_kb=800,
    )
    assert len(res_dc) == 4
    assert res_dc.values("global_zram_compress_ms") == [2.25, 2.25, 2.25, 2.25]
    assert res_dc.values("global_zram_compress_cost_some") == [9.0, 9.0, 9.0, 9.0]
    assert res_dc.values("sys_psi_some_avg10") == [11.0, 11.0, 11.0, 11.0]
    assert res_dc.values("global_swapped_kb") == [300, 300, 300, 300]
    assert res_dc.values("zram_peak_kb") == [200, 200, 200, 200]


# ---------------------------------------------------------------------------
# 走查 BZ：网格级校验与「未配 zram_compress 时 compressibility 轴空转」
# ---------------------------------------------------------------------------


def test_walkthrough_bz_grid_zram_axis_validation_and_plain_link():
    """走查 BZ：非法 order / 非法 compressibility 包成 `参数组合 ... 非法`（保留 `__cause__`）；基准 link 未配
    `zram_compress` 时扫 `link.zram_compress.*` 轴报错、扫 `group.fg.compressibility` 轴空转（c 被忽略 → 与纯线性一致）。"""
    with pytest.raises(ValueError, match="参数组合 .* 非法") as ei:
        run_memcg_global_grid(
            _groups(),
            _members,
            STEPS,
            {"link.zram_compress.order": ["bad"]},
            config=_config(),
            link=_link(),
            free_kb=800,
        )
    assert isinstance(ei.value.__cause__, ValueError)
    assert "order 必须是 'adj' 或 'cost' 之一" in str(ei.value.__cause__)

    with pytest.raises(ValueError, match="参数组合 .* 非法") as ei2:
        run_memcg_global_grid(
            _groups(),
            _members,
            STEPS,
            {"link.zram_compress.some_per_compress_ms": [1.0]},
            config=_config(),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=800,
        )
    assert isinstance(ei2.value.__cause__, ValueError)
    assert "需要 base link 已配置 zram_compress" in str(ei2.value.__cause__)

    with pytest.raises(ValueError, match="参数组合 .* 非法") as ei3:
        run_memcg_global_grid(
            _groups_default_c(),
            _members,
            STEPS,
            {"group.fg.compressibility": [0.0]},
            config=_config(),
            link=_link(),
            free_kb=800,
        )
    assert "compressibility 必须在 (0, 1] 内" in str(ei3.value.__cause__)

    with pytest.raises(ValueError, match="未知的组"):
        run_memcg_global_grid(
            _groups_default_c(),
            _members,
            STEPS,
            {"group.nope.compressibility": [0.5]},
            config=_config(),
            link=_link(),
            free_kb=800,
        )

    # 基准 link 未配 zram_compress：c 轴 3 个取值结果完全相同（c 被忽略），也确认不抛错
    plain = run_memcg_global_grid(
        _groups_default_c(),
        _members,
        STEPS,
        {"group.fg.compressibility": [0.25, 0.5, 1.0]},
        config=_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    assert plain.values("global_swapped_kb") == [299, 299, 299]
    assert plain.values("free_kb") == [500, 500, 500]
    assert plain.values("zram_peak_kb") == [99, 99, 99]
    assert plain.values("global_zram_compress_ms") == [0.0, 0.0, 0.0]
    assert plain.values("global_zram_compress_cost_some") == [0.0, 0.0, 0.0]
    assert plain.values("sys_psi_some_avg10") == [2.0, 2.0, 2.0]


# ---------------------------------------------------------------------------
# 走查 CA：memcg_global_cost_benefit 默认 PARETO_METRICS 纳入非线性两键
# ---------------------------------------------------------------------------


def test_walkthrough_ca_cost_benefit_default_pareto_includes_zram_compress_metrics():
    """走查 CA：BS 底座（BN + `low_kb (400, 500)` × `protect_low (True,)`）上默认 `PARETO_METRICS` 6 键：
    新增的 `zram_compress_ms` / `zram_compress_cost_some` 让 low 400 行（2.235 / 8.94 / zram 峰值 198）严格支配
    low 500 行（2.25 / 9.0 / 200）→ 默认 `pareto()` 仍只留 low 400；未配 `link.zram_compress` 时新两键恒 0.0（AY 报告不变）。"""
    assert PARETO_METRICS == (
        "under_min_peak_kb",
        "compress_ms",
        "swap_cost_some",
        "zram_peak_kb",
        "zram_compress_ms",
        "zram_compress_cost_some",
    )
    report = run_memcg_global_cost_benefit_scan(
        _groups(),
        _members,
        STEPS,
        low_kb=(400, 500),
        protect_low=(True,),
        config=_config(),
        link=_link(),
        free_kb=800,
    )
    r400 = report.find(400, True)
    r500 = report.find(500, True)
    assert (
        r400.zram_peak_kb,
        r400.zram_compress_ms,
        r400.zram_compress_cost_some,
        r400.free_floor_kb,
    ) == (198, 2.235, 8.94, 400)
    assert (
        r500.zram_peak_kb,
        r500.zram_compress_ms,
        r500.zram_compress_cost_some,
        r500.free_floor_kb,
    ) == (200, 2.25, 9.0, 400)
    assert report.pareto() == [r400]
    # 显式只扫两本账任一本时也保留 low 400
    assert report.pareto(("swap_cost_some", "zram_compress_cost_some")) == [r400]
    # 评分（两新键各权重 1.0）：两键同时 1.0 归一的 low 500 得 2.0，low 400 得 0.0
    ranked = report.score({"zram_compress_ms": 1.0, "zram_compress_cost_some": 1.0})
    assert [(row.low_kb, s) for row, s in ranked] == [(400, 0.0), (500, 2.0)]
