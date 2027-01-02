"""整机联动代价-收益预设扫描接入非线性 zram 轴（knowledge/04 第 4.13 节，7.28）。

覆盖：`run_memcg_global_cost_benefit_scan` 的 4 条新可选轴——3 条 `link.zram_compress.<字段>` 轴
（`zram_compress_ms_per_mb` / `zram_compress_incompressible_ms_per_mb` / `zram_compress_some_per_compress_ms`）
与 1 条 `group.<compressibility_group>.compressibility` 轴（`compressibility_group` + `group_compressibility`），
以及：常量与规范轴名（`canonical_global_axis_name` 原样回写）、默认扫描的新快照字段（走查 CB）、
未配 `link.zram_compress` 时快照为 None 且 c 轴空转、走查 CC（BN 底座上
`link.zram_compress.some_per_compress_ms` [0.0, 2.0, 4.0] × low (400, 500) 6 行：耗时不变、some 2.0 / 6.47 / 10.94）、
走查 CD（`compress_ms_per_mb` [0.0, 5.12] × `incompressible_ms_per_mb` [10.24, 20.48] 2×2）、
走查 CE（`group.fg.compressibility` [0.25, 0.5, 1.0]：free 350 / 400 / 500、zram 250 / 200 / 99、ms 2.625 / 2.25 / 1.495）、
走查 CF（`some_per_compress_ms` [0.0, 4.0] × `group.fg.compressibility` [0.5, 1.0] 2×2 混合）、
走查 CG（空轴 / 非法组合 / 未配 zram_compress 扫 zram 轴 / max_points 护栏）。

数值全部由 `memcg.py` + `memcg_global.py` + `zram_compress.py` + `memcg_global_whatif.py` 的确定性规则手算，
不依赖 pytest 以外任何库。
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
    GROUP_COMPRESSIBILITY_AXIS_TEMPLATE,
    OPTIONAL_AXES,
    PARETO_METRICS,
    ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS,
    ZRAM_COMPRESS_MS_AXIS,
    ZRAM_COMPRESS_SOME_AXIS,
    group_compressibility_axis,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import canonical_global_axis_name
from sysperf.zram_compress import ZramCompressConfig


# ---------------------------------------------------------------------------
# 公共场景与配置（与走查 BN ~ CA 同底座）
# ---------------------------------------------------------------------------


def _zc(**overrides):
    """统一的非线性 zram 配置：b=5.12、h=10.24、d=5.12、k=0.512、some=4.0/ms。"""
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


def _plain_link():
    """未配置 zram_compress 的整机联动配置（线性口径）。"""
    return GlobalLinkConfig(min_kb=200, low_kb=500)


def _rounded(mapping):
    """主效应 / 交叉表是算术均值（`sum / n`），浮点末位可能差 1 ulp，断言前统一 round 到 6 位。"""
    return {k: round(v, 6) for k, v in mapping.items()}


# ---------------------------------------------------------------------------
# 常量、规范轴名、OPTIONAL_AXES
# ---------------------------------------------------------------------------


def test_zram_axis_constants_and_canonical_names():
    """4 条新轴的常量写法就是 `memcg_global_whatif.canonical_global_axis_name` 的规范名。"""
    assert ZRAM_COMPRESS_MS_AXIS == "link.zram_compress.compress_ms_per_mb"
    assert ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS == "link.zram_compress.incompressible_ms_per_mb"
    assert ZRAM_COMPRESS_SOME_AXIS == "link.zram_compress.some_per_compress_ms"
    assert GROUP_COMPRESSIBILITY_AXIS_TEMPLATE == "group.{group}.compressibility"
    assert group_compressibility_axis("fg") == "group.fg.compressibility"
    for name in (
        ZRAM_COMPRESS_MS_AXIS,
        ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS,
        ZRAM_COMPRESS_SOME_AXIS,
        group_compressibility_axis("fg"),
        group_compressibility_axis("bg"),
    ):
        assert canonical_global_axis_name(name) == name
    # 7.28 起 6 条；7.31 起末尾再加 3 条 LMKD 轴（见 knowledge/04 4.16）
    assert OPTIONAL_AXES == (
        "compress_ms_per_mb",
        "swap_cost_some_per_mb",
        "zram_compress_ms_per_mb",
        "zram_compress_incompressible_ms_per_mb",
        "zram_compress_some_per_compress_ms",
        "group_compressibility",
        "lmkd_min_adj",
        "lmkd_kill_timeout_ms",
        "lmkd_kill_heaviest",
    )
    # 默认帕累托指标 7.28 不变（仍 6 键）
    assert PARETO_METRICS == (
        "under_min_peak_kb",
        "compress_ms",
        "swap_cost_some",
        "zram_peak_kb",
        "zram_compress_ms",
        "zram_compress_cost_some",
    )


# ---------------------------------------------------------------------------
# 走查 CB：默认扫描（BS 底座）的新快照字段
# ---------------------------------------------------------------------------


def test_walkthrough_cb_default_scan_snapshot_fields():
    """走查 CB：BS 底座（BN + `low_kb (400, 500)` × `protect_low (True,)`）不扫新轴 → 新快照取 base 值、
    新报告属性为空；两行指标与走查 BS 逐字段一致，重复调用结果相等。"""
    def _run():
        return run_memcg_global_cost_benefit_scan(
            _groups(),
            _members,
            STEPS,
            low_kb=(400, 500),
            protect_low=(True,),
            config=_config(),
            link=_link(),
            free_kb=800,
        )

    report = _run()
    assert report == _run()
    assert len(report) == 2
    assert report.axis_names == ("link.low_kb", "link.protect_low")
    # 没扫新轴 → 报告层 4 条新轴属性为空 / 组名 None
    assert report.zram_compress_ms_per_mb == ()
    assert report.zram_compress_incompressible_ms_per_mb == ()
    assert report.zram_compress_some_per_compress_ms == ()
    assert report.compressibility_group is None
    assert report.group_compressibility == ()

    # 行快照：配了 zram_compress 没扫 → 取 base 值；未指定 compressibility_group → None
    assert [r.zram_compress_ms_per_mb for r in report.rows] == [5.12, 5.12]
    assert [r.zram_compress_incompressible_ms_per_mb for r in report.rows] == [10.24, 10.24]
    assert [r.zram_compress_some_per_compress_ms for r in report.rows] == [4.0, 4.0]
    assert [r.group_compressibility for r in report.rows] == [None, None]

    # 两行指标（走查 BS 逐字段）
    assert [r.swapped_kb for r in report.rows] == [298, 300]
    assert [r.free_floor_kb for r in report.rows] == [400, 400]
    assert [r.zram_peak_kb for r in report.rows] == [198, 200]
    assert [r.zram_compress_ms for r in report.rows] == [2.235, 2.25]
    assert [r.zram_compress_cost_some for r in report.rows] == [8.94, 9.0]
    assert [r.sys_psi_some_avg10 for r in report.rows] == [10.94, 11.0]
    assert [r.sys_psi_peak_some_avg10 for r in report.rows] == [10.94, 11.0]
    assert [r.sys_psi_full_avg10 for r in report.rows] == [0.0, 0.0]
    assert [r.protected_steps_total for r in report.rows] == [1, 1]
    assert [r.donor_steps_total for r in report.rows] == [1, 1]
    assert [r.under_min_steps for r in report.rows] == [0, 0]

    assert report.find(400, True) is report.rows[0]
    assert report.find(500, True) is report.rows[1]
    # 默认 6 键前沿：low 400 行（峰值 198 / 2.235 ms / 8.94 点）严格支配 low 500 行（200 / 2.25 / 9.0）
    assert report.pareto() == [report.rows[0]]


def test_plain_link_snapshots_none_and_group_axis_inert():
    """未配 `link.zram_compress`：3 条 zram 快照为 None、`group.fg.compressibility` 轴仍可扫但纯空转
    （c 被忽略 → 三点逐字段相同，默认前沿只留先出现的 c=0.25）。"""
    report = run_memcg_global_cost_benefit_scan(
        _groups_default_c(),
        _members,
        STEPS,
        low_kb=(500,),
        protect_low=(True,),
        compressibility_group="fg",
        group_compressibility=(0.25, 0.5, 1.0),
        config=_config(),
        link=_plain_link(),
        free_kb=800,
    )
    assert len(report) == 3
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "group.fg.compressibility",
    )
    assert report.compressibility_group == "fg"
    assert report.group_compressibility == (0.25, 0.5, 1.0)
    assert report.zram_compress_ms_per_mb == ()
    assert [r.swapped_kb for r in report.rows] == [299, 299, 299]
    assert [r.free_floor_kb for r in report.rows] == [500, 500, 500]
    assert [r.zram_peak_kb for r in report.rows] == [99, 99, 99]
    assert [r.zram_compress_ms for r in report.rows] == [0.0, 0.0, 0.0]
    assert [r.zram_compress_cost_some for r in report.rows] == [0.0, 0.0, 0.0]
    assert [r.sys_psi_some_avg10 for r in report.rows] == [2.0, 2.0, 2.0]
    # 未配 zram_compress → 3 条 zram 快照 None；c 轴快照照常跟随
    assert [r.zram_compress_ms_per_mb for r in report.rows] == [None, None, None]
    assert [r.zram_compress_incompressible_ms_per_mb for r in report.rows] == [None, None, None]
    assert [r.zram_compress_some_per_compress_ms for r in report.rows] == [None, None, None]
    assert [r.group_compressibility for r in report.rows] == [0.25, 0.5, 1.0]
    # 三行默认 6 键向量完全相同（(0, 0, 0, 99, 0.0, 0.0)）→ 只留先出现的 c=0.25
    assert report.pareto() == [report.rows[0]]
    assert report.find(500, True, group_compressibility=0.5) is report.rows[1]


# ---------------------------------------------------------------------------
# 走查 CC：link.zram_compress.some_per_compress_ms × low_kb
# ---------------------------------------------------------------------------


def _cc_report():
    return run_memcg_global_cost_benefit_scan(
        _groups(),
        _members,
        STEPS,
        low_kb=(400, 500),
        protect_low=(True,),
        zram_compress_some_per_compress_ms=(0.0, 2.0, 4.0),
        config=_config(),
        link=_link(),
        free_kb=800,
    )


def test_walkthrough_cc_scan_some_per_compress_ms_axis():
    """走查 CC：BN 底座上 `link.zram_compress.some_per_compress_ms` [0.0, 2.0, 4.0] × low (400, 500) 6 行。
    耗时由 b / h / c 决定（2.235 / 2.25 不变），k 只在 > 0 时把 `round(ms × k, 3)` 经 `add_some` 叠到整机 some。"""
    report = _cc_report()
    assert len(report) == 6
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.zram_compress.some_per_compress_ms",
    )
    assert report.zram_compress_some_per_compress_ms == (0.0, 2.0, 4.0)
    assert report.zram_compress_ms_per_mb == ()
    assert report.zram_compress_incompressible_ms_per_mb == ()
    assert report.compressibility_group is None
    assert report.group_compressibility == ()
    # 点序 = product(low_kb, protect_low, some_per_compress_ms)
    assert [(r.low_kb, r.zram_compress_some_per_compress_ms) for r in report.rows] == [
        (400, 0.0),
        (400, 2.0),
        (400, 4.0),
        (500, 0.0),
        (500, 2.0),
        (500, 4.0),
    ]
    # 回收面逐点不变：low 400 → swapped 298 / 峰值 198；low 500 → 300 / 200
    assert [r.swapped_kb for r in report.rows] == [298, 298, 298, 300, 300, 300]
    assert [r.zram_peak_kb for r in report.rows] == [198, 198, 198, 200, 200, 200]
    assert [r.free_floor_kb for r in report.rows] == [400] * 6
    # 非线性耗时只随 c / b / h 变，k 轴逐点相同
    assert [r.zram_compress_ms for r in report.rows] == [2.235, 2.235, 2.235, 2.25, 2.25, 2.25]
    # cost_some = round(ms × k, 3)：low 400 → 0.0 / 4.47 / 8.94；low 500 → 0.0 / 4.5 / 9.0
    assert [r.zram_compress_cost_some for r in report.rows] == [
        0.0,
        4.47,
        8.94,
        0.0,
        4.5,
        9.0,
    ]
    # 整机 some = observe(kswapd) 2.0 + cost_some（k=0 不调 add_some）
    assert [r.sys_psi_some_avg10 for r in report.rows] == [
        2.0,
        6.47,
        10.94,
        2.0,
        6.5,
        11.0,
    ]
    assert [r.sys_psi_peak_some_avg10 for r in report.rows] == [
        2.0,
        6.47,
        10.94,
        2.0,
        6.5,
        11.0,
    ]
    assert [r.sys_psi_full_avg10 for r in report.rows] == [0.0] * 6
    assert [r.under_min_peak_kb for r in report.rows] == [0] * 6
    assert [r.protected_steps_total for r in report.rows] == [1] * 6
    # 轴快照：k 逐行跟随；b / h / some base 值不变；未指定 compressibility_group → None
    assert [r.zram_compress_some_per_compress_ms for r in report.rows] == [
        0.0,
        2.0,
        4.0,
        0.0,
        2.0,
        4.0,
    ]
    assert [r.zram_compress_ms_per_mb for r in report.rows] == [5.12] * 6
    assert [r.zram_compress_incompressible_ms_per_mb for r in report.rows] == [10.24] * 6
    assert [r.group_compressibility for r in report.rows] == [None] * 6

    # 默认 6 键前沿：row0（low 400，k=0：峰值 198 / 2.235 ms / 0.0 点）支配其余 5 行（k=0 的 low 500 行峰值 / 耗时都更大）
    assert report.pareto() == [report.rows[0]]
    assert report.pareto(("zram_compress_cost_some", "under_min_peak_kb")) == [report.rows[0]]
    # score：cost_some span 9（0.0 → 0.0 / 4.47 → 0.496667 / 8.94 → 0.993333 / 4.5 → 0.5 / 9.0 → 1.0），稳定升序
    ranked = report.score({"zram_compress_cost_some": 1.0})
    assert [(r.low_kb, r.zram_compress_some_per_compress_ms, s) for r, s in ranked] == [
        (400, 0.0, 0.0),
        (500, 0.0, 0.0),
        (400, 2.0, 0.496667),
        (500, 2.0, 0.5),
        (400, 4.0, 0.993333),
        (500, 4.0, 1.0),
    ]
    # 主效应：k 0 / 2 / 4 各 2 点（low 400 + low 500）→ some 2.0 / 6.485 / 10.97
    assert _rounded(
        report.grid.marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10")
    ) == {0.0: 2.0, 2.0: 6.485, 4.0: 10.97}
    assert report.grid.values("global_swapped_kb") == [298, 298, 298, 300, 300, 300]

    assert report.find(500, True, zram_compress_some_per_compress_ms=2.0) is report.rows[4]
    assert report.find(400, True, zram_compress_some_per_compress_ms=4.0) is report.rows[2]
    with pytest.raises(
        ValueError,
        match="匹配到 3 行，请补全其余轴: zram_compress_some_per_compress_ms",
    ):
        report.find(400, True)


# ---------------------------------------------------------------------------
# 走查 CD：link.zram_compress.compress_ms_per_mb × incompressible_ms_per_mb
# ---------------------------------------------------------------------------


def _cd_report():
    return run_memcg_global_cost_benefit_scan(
        _groups(),
        _members,
        STEPS,
        low_kb=(500,),
        protect_low=(True,),
        zram_compress_ms_per_mb=(0.0, 5.12),
        zram_compress_incompressible_ms_per_mb=(10.24, 20.48),
        config=_config(),
        link=_link(),
        free_kb=800,
    )


def test_walkthrough_cd_scan_compress_and_incompressible_axes():
    """走查 CD：`link.zram_compress.compress_ms_per_mb` [0.0, 5.12] × `incompressible_ms_per_mb` [10.24, 20.48]
    2×2（换出固定 300 kB、fg c=0.5 → 耗时 `(150b + 150h) / 1024`：1.5 / 3.0 / 2.25 / 3.75 ms）。"""
    report = _cd_report()
    assert len(report) == 4
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.zram_compress.compress_ms_per_mb",
        "link.zram_compress.incompressible_ms_per_mb",
    )
    assert report.zram_compress_ms_per_mb == (0.0, 5.12)
    assert report.zram_compress_incompressible_ms_per_mb == (10.24, 20.48)
    assert report.zram_compress_some_per_compress_ms == ()
    assert report.group_compressibility == ()
    assert [r.low_kb for r in report.rows] == [500] * 4
    assert [r.protect_low for r in report.rows] == [True] * 4
    # 点序 = product(compress_ms_per_mb, incompressible_ms_per_mb)
    assert [
        (r.zram_compress_ms_per_mb, r.zram_compress_incompressible_ms_per_mb)
        for r in report.rows
    ] == [(0.0, 10.24), (0.0, 20.48), (5.12, 10.24), (5.12, 20.48)]
    # 线性系数只改非线性耗时账本，回收面逐点不变
    assert [r.swapped_kb for r in report.rows] == [300, 300, 300, 300]
    assert [r.free_floor_kb for r in report.rows] == [400, 400, 400, 400]
    assert [r.zram_peak_kb for r in report.rows] == [200, 200, 200, 200]
    assert [r.under_min_peak_kb for r in report.rows] == [0, 0, 0, 0]
    # 耗时：1.5 / 3.0 / 2.25 / 3.75 ms → cost_some × 4.0：6.0 / 12.0 / 9.0 / 15.0 → some：8.0 / 14.0 / 11.0 / 17.0
    assert [r.zram_compress_ms for r in report.rows] == [1.5, 3.0, 2.25, 3.75]
    assert [r.zram_compress_cost_some for r in report.rows] == [6.0, 12.0, 9.0, 15.0]
    assert [r.sys_psi_some_avg10 for r in report.rows] == [8.0, 14.0, 11.0, 17.0]
    assert [r.sys_psi_peak_some_avg10 for r in report.rows] == [8.0, 14.0, 11.0, 17.0]
    assert [r.zram_compress_some_per_compress_ms for r in report.rows] == [4.0] * 4
    assert [r.group_compressibility for r in report.rows] == [None] * 4

    # 默认 6 键前沿： (0.0, 10.24) 点耗时 1.5 ms / 6.0 点最小，支配其余 3 点
    assert report.pareto() == [report.rows[0]]
    assert report.pareto(("zram_compress_ms", "zram_compress_cost_some")) == [report.rows[0]]
    # 主效应：b 轴 0.0 → (1.5 + 3.0) / 2 = 2.25、5.12 → (2.25 + 3.75) / 2 = 3.0；
    # h 轴 10.24 → (1.5 + 2.25) / 2 = 1.875、20.48 → (3.0 + 3.75) / 2 = 3.375
    assert report.grid.marginal("link.zram_compress.compress_ms_per_mb", "global_zram_compress_ms") == {
        0.0: 2.25,
        5.12: 3.0,
    }
    assert report.grid.marginal(
        "link.zram_compress.incompressible_ms_per_mb", "global_zram_compress_ms"
    ) == {10.24: 1.875, 20.48: 3.375}
    assert report.grid.pivot(
        "link.zram_compress.compress_ms_per_mb",
        "link.zram_compress.incompressible_ms_per_mb",
        "global_zram_compress_cost_some",
    ) == {
        (0.0, 10.24): 6.0,
        (0.0, 20.48): 12.0,
        (5.12, 10.24): 9.0,
        (5.12, 20.48): 15.0,
    }

    row = report.find(
        500,
        True,
        zram_compress_ms_per_mb=5.12,
        zram_compress_incompressible_ms_per_mb=20.48,
    )
    assert row is report.rows[3]
    assert (row.zram_compress_ms, row.zram_compress_cost_some, row.sys_psi_some_avg10) == (
        3.75,
        15.0,
        17.0,
    )
    with pytest.raises(
        ValueError,
        match="匹配到 2 行，请补全其余轴: zram_compress_incompressible_ms_per_mb",
    ):
        report.find(500, True, zram_compress_ms_per_mb=5.12)


# ---------------------------------------------------------------------------
# 走查 CE：group.fg.compressibility
# ---------------------------------------------------------------------------


def _ce_report():
    return run_memcg_global_cost_benefit_scan(
        _groups_default_c(),
        _members,
        STEPS,
        low_kb=(500,),
        protect_low=(True,),
        compressibility_group="fg",
        group_compressibility=(0.25, 0.5, 1.0),
        config=_config(),
        link=_link(),
        free_kb=800,
    )


def test_walkthrough_ce_scan_group_compressibility_axis():
    """走查 CE：fg 默认 c=1.0 底座上 `group.fg.compressibility` [0.25, 0.5, 1.0]（low 500 保护开）：
    r_eff 1.2 / 1.5 / 3.0 → free 350 / 400 / 500、zram 250 / 200 / 99、ms 2.625 / 2.25 / 1.495、some 12.5 / 11.0 / 7.98。"""
    report = _ce_report()
    assert len(report) == 3
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "group.fg.compressibility",
    )
    assert report.compressibility_group == "fg"
    assert report.group_compressibility == (0.25, 0.5, 1.0)
    assert report.zram_compress_ms_per_mb == ()
    assert report.zram_compress_incompressible_ms_per_mb == ()
    assert report.zram_compress_some_per_compress_ms == ()
    assert [r.group_compressibility for r in report.rows] == [0.25, 0.5, 1.0]
    assert [r.low_kb for r in report.rows] == [500] * 3
    assert [r.protect_low for r in report.rows] == [True] * 3
    # 换出面：swapped [300, 300, 299]、free_floor [350, 400, 500]、zram_peak [250, 200, 99]
    assert [r.swapped_kb for r in report.rows] == [300, 300, 299]
    assert [r.free_floor_kb for r in report.rows] == [350, 400, 500]
    assert [r.zram_peak_kb for r in report.rows] == [250, 200, 99]
    # 非线性两本账与 some：c=0.25 → 2.625 ms / 10.5 点 → some 12.5；c=1.0 → 1.495 / 5.98 → 7.98
    assert [r.zram_compress_ms for r in report.rows] == [2.625, 2.25, 1.495]
    assert [r.zram_compress_cost_some for r in report.rows] == [10.5, 9.0, 5.98]
    assert [r.sys_psi_some_avg10 for r in report.rows] == [12.5, 11.0, 7.98]
    assert [r.sys_psi_peak_some_avg10 for r in report.rows] == [12.5, 11.0, 7.98]
    assert [r.under_min_peak_kb for r in report.rows] == [0, 0, 0]
    assert [r.protected_steps_total for r in report.rows] == [1, 1, 1]
    assert [r.donor_steps_total for r in report.rows] == [1, 1, 1]
    # 未扫的三条 zram 快照取 base link.zram_compress 的值
    assert [r.zram_compress_ms_per_mb for r in report.rows] == [5.12, 5.12, 5.12]
    assert [r.zram_compress_incompressible_ms_per_mb for r in report.rows] == [10.24] * 3
    assert [r.zram_compress_some_per_compress_ms for r in report.rows] == [4.0, 4.0, 4.0]

    # 默认 6 键前沿：c=1.0 行（峰值 99 / 1.495 ms / 5.98 点）严格支配另两行
    assert report.pareto() == [report.rows[2]]
    # 收益指标 free_floor_kb 须标 maximize：最大 500 的 c=1.0 独占前沿
    assert report.pareto(("free_floor_kb",), maximize=("free_floor_kb",)) == [report.rows[2]]
    # score：free_floor 350 / 400 / 500，maximize 归一化 (500 − x) / 150 → 1.0 / 0.666667 / 0.0
    ranked = report.score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))
    assert [(r.group_compressibility, s) for r, s in ranked] == [
        (1.0, 0.0),
        (0.5, 0.666667),
        (0.25, 1.0),
    ]
    # 主效应：每档只有 1 点（low 500 保护开）
    assert report.grid.marginal("group.fg.compressibility", "free_floor_kb") == {
        0.25: 350.0,
        0.5: 400.0,
        1.0: 500.0,
    }
    assert report.grid.marginal("group.fg.compressibility", "global_zram_compress_ms") == {
        0.25: 2.625,
        0.5: 2.25,
        1.0: 1.495,
    }

    assert report.find(500, True, group_compressibility=0.5) is report.rows[1]
    with pytest.raises(ValueError, match="匹配到 3 行，请补全其余轴: group_compressibility"):
        report.find(500, True)


# ---------------------------------------------------------------------------
# 走查 CF：some_per_compress_ms × group.fg.compressibility 混合 2×2
# ---------------------------------------------------------------------------


def _cf_report():
    return run_memcg_global_cost_benefit_scan(
        _groups_default_c(),
        _members,
        STEPS,
        low_kb=(500,),
        protect_low=(True,),
        zram_compress_some_per_compress_ms=(0.0, 4.0),
        compressibility_group="fg",
        group_compressibility=(0.5, 1.0),
        config=_config(),
        link=_link(),
        free_kb=800,
    )


def test_walkthrough_cf_mixed_some_axis_x_compressibility_axis():
    """走查 CF：`zram_compress_some_per_compress_ms` [0.0, 4.0] × `compressibility_group="fg"` +
    `group_compressibility` [0.5, 1.0] 混合 2×2（等价走查 BX 的 4 个点，但走代价-收益账本与报告查询）。"""
    report = _cf_report()
    assert len(report) == 4
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.zram_compress.some_per_compress_ms",
        "group.fg.compressibility",
    )
    assert report.zram_compress_some_per_compress_ms == (0.0, 4.0)
    assert report.compressibility_group == "fg"
    assert report.group_compressibility == (0.5, 1.0)
    # 点序 = product(some_per_compress_ms, group_compressibility)
    assert [
        (r.zram_compress_some_per_compress_ms, r.group_compressibility)
        for r in report.rows
    ] == [(0.0, 0.5), (0.0, 1.0), (4.0, 0.5), (4.0, 1.0)]
    assert [r.swapped_kb for r in report.rows] == [300, 299, 300, 299]
    assert [r.free_floor_kb for r in report.rows] == [400, 500, 400, 500]
    assert [r.zram_peak_kb for r in report.rows] == [200, 99, 200, 99]
    # 耗时由 c 决定（2.25 / 1.495），cost_some = round(ms × k, 3)（k=0 → 0.0 不调 add_some）
    assert [r.zram_compress_ms for r in report.rows] == [2.25, 1.495, 2.25, 1.495]
    assert [r.zram_compress_cost_some for r in report.rows] == [0.0, 0.0, 9.0, 5.98]
    assert [r.sys_psi_some_avg10 for r in report.rows] == [2.0, 2.0, 11.0, 7.98]
    assert [r.sys_psi_peak_some_avg10 for r in report.rows] == [2.0, 2.0, 11.0, 7.98]
    # 轴快照：两轴逐行跟随，未扫的 b / h 取 base 值
    assert [r.zram_compress_ms_per_mb for r in report.rows] == [5.12] * 4
    assert [r.zram_compress_incompressible_ms_per_mb for r in report.rows] == [10.24] * 4

    # 默认 6 键前沿：(0.0, 1.0) 行（峰值 99 / 1.495 ms / 0.0 点）支配其余 3 行
    assert report.pareto() == [report.rows[1]]
    assert report.pareto(
        ("zram_compress_ms", "zram_compress_cost_some", "zram_peak_kb")
    ) == [report.rows[1]]
    # score：cost_some span 9（0.0 / 0.0 / 1.0 / 0.664444）→ 稳定升序 [(0,0.5), (0,1.0), (4,1.0), (4,0.5)]
    ranked = report.score({"zram_compress_cost_some": 1.0})
    assert [
        (r.zram_compress_some_per_compress_ms, r.group_compressibility, s)
        for r, s in ranked
    ] == [
        (0.0, 0.5, 0.0),
        (0.0, 1.0, 0.0),
        (4.0, 1.0, 0.664444),
        (4.0, 0.5, 1.0),
    ]
    # 主效应（算术均值，断言前 round 6）：c 轴 0.5 → (2.0 + 11.0)/2 = 6.5、1.0 → (2.0 + 7.98)/2 = 4.99；
    # k 轴 0.0 → 2.0、4.0 → (11.0 + 7.98)/2 = 9.49
    assert _rounded(
        report.grid.marginal("group.fg.compressibility", "sys_psi_some_avg10")
    ) == {0.5: 6.5, 1.0: 4.99}
    assert _rounded(
        report.grid.marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10")
    ) == {0.0: 2.0, 4.0: 9.49}
    assert report.grid.pivot(
        "link.zram_compress.some_per_compress_ms",
        "group.fg.compressibility",
        "sys_psi_some_avg10",
    ) == {
        (0.0, 0.5): 2.0,
        (0.0, 1.0): 2.0,
        (4.0, 0.5): 11.0,
        (4.0, 1.0): 7.98,
    }

    row = report.find(
        500,
        True,
        zram_compress_some_per_compress_ms=4.0,
        group_compressibility=1.0,
    )
    assert row is report.rows[3]
    assert (row.zram_compress_cost_some, row.sys_psi_some_avg10, row.free_floor_kb) == (
        5.98,
        7.98,
        500,
    )
    with pytest.raises(ValueError, match="匹配到 2 行，请补全其余轴: group_compressibility"):
        report.find(500, True, zram_compress_some_per_compress_ms=4.0)
    with pytest.raises(
        ValueError,
        match="匹配到 2 行，请补全其余轴: zram_compress_some_per_compress_ms",
    ):
        report.find(500, True, group_compressibility=1.0)


# ---------------------------------------------------------------------------
# 走查 CG：校验与护栏
# ---------------------------------------------------------------------------


def test_walkthrough_cg_zram_axis_validation_and_guards():
    """走查 CG：空轴 / `compressibility_group` 与 `group_compressibility` 配对 / 未知组 / 非法系数与 c /
    未配 `link.zram_compress` 扫 zram 轴 / `max_points` 护栏。"""
    def _scan(**kwargs):
        params = dict(
            low_kb=(500,),
            protect_low=(True,),
            config=_config(),
            link=_link(),
            free_kb=800,
        )
        params.update(kwargs)
        return run_memcg_global_cost_benefit_scan(
            _groups_default_c(), _members, STEPS, **params
        )

    # 空轴：4 条新轴各自 <名> 不能为空
    with pytest.raises(ValueError, match="zram_compress_ms_per_mb 不能为空"):
        _scan(zram_compress_ms_per_mb=())
    with pytest.raises(ValueError, match="zram_compress_incompressible_ms_per_mb 不能为空"):
        _scan(zram_compress_incompressible_ms_per_mb=())
    with pytest.raises(ValueError, match="zram_compress_some_per_compress_ms 不能为空"):
        _scan(zram_compress_some_per_compress_ms=())
    with pytest.raises(ValueError, match="group_compressibility 不能为空"):
        _scan(compressibility_group="fg", group_compressibility=())

    # 组轴配对：缺 compressibility_group / 缺 group_compressibility / 未知组
    with pytest.raises(
        ValueError, match="group_compressibility 轴需要同时指定 compressibility_group"
    ):
        _scan(group_compressibility=(0.5,))
    with pytest.raises(
        ValueError, match="compressibility_group 需要同时提供 group_compressibility"
    ):
        _scan(compressibility_group="fg")
    with pytest.raises(ValueError) as ei_group:
        _scan(compressibility_group="nope", group_compressibility=(0.5,))
    assert str(ei_group.value) == "未知的组: 'nope'（可用的组: bg, fg）"

    # 非法 zram 系数经 apply_global_axes 包成 参数组合 {...} 非法: some_per_compress_ms 不能为负
    with pytest.raises(ValueError) as ei_neg:
        _scan(zram_compress_some_per_compress_ms=(-0.5,))
    assert str(ei_neg.value) == (
        "参数组合 {link.low_kb=500, link.protect_low=True, "
        "link.zram_compress.some_per_compress_ms=-0.5} 非法: some_per_compress_ms 不能为负"
    )
    assert isinstance(ei_neg.value.__cause__, ValueError)

    # 非法 compressibility（c=0.0）→ 参数组合 {...} 非法: compressibility 必须在 (0, 1] 内
    with pytest.raises(ValueError) as ei_c:
        _scan(compressibility_group="fg", group_compressibility=(0.0,))
    assert str(ei_c.value) == (
        "参数组合 {link.low_kb=500, link.protect_low=True, group.fg.compressibility=0.0} "
        "非法: compressibility 必须在 (0, 1] 内"
    )
    assert isinstance(ei_c.value.__cause__, ValueError)

    # 基准 link 未配 zram_compress 时扫 zram 轴 → 参数组合 {...} 非法: link.zram_compress.* 轴需要 base link
    with pytest.raises(ValueError) as ei_plain:
        _scan(
            link=_plain_link(),
            zram_compress_some_per_compress_ms=(1.0,),
        )
    assert str(ei_plain.value) == (
        "参数组合 {link.low_kb=500, link.protect_low=True, "
        "link.zram_compress.some_per_compress_ms=1.0} 非法: "
        "link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）"
    )
    assert isinstance(ei_plain.value.__cause__, ValueError)

    # max_points 护栏：2 low × 2 protect × 2 some × 2 c = 16 点 > 2
    with pytest.raises(ValueError, match="参数网格共 16 个点，超过 max_points=2"):
        _scan(
            low_kb=(400, 500),
            protect_low=(True, False),
            zram_compress_some_per_compress_ms=(0.0, 4.0),
            compressibility_group="fg",
            group_compressibility=(0.5, 1.0),
            max_points=2,
        )

    # 旧可选轴与新轴混排时轴序仍固定：low → protect → compress_ms_per_mb →
    # zram_compress.compress_ms_per_mb → zram_compress.some_per_compress_ms → group.fg.compressibility
    mixed = _scan(
        low_kb=(500,),
        protect_low=(True,),
        compress_ms_per_mb=(4.0,),
        zram_compress_some_per_compress_ms=(0.0, 4.0),
        zram_compress_ms_per_mb=(5.12,),
        compressibility_group="fg",
        group_compressibility=(0.5,),
    )
    assert mixed.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.compress_ms_per_mb",
        "link.zram_compress.compress_ms_per_mb",
        "link.zram_compress.some_per_compress_ms",
        "group.fg.compressibility",
    )
    # 线性 compress_ms = round(300 × 4 / 1024, 3) = 1.172（只记账、不改 PSI）；非线性仍 2.25 ms（b=5.12 不变）；
    # some = observe(kswapd) 2.0 + cost_some（k=0 → 0.0 / k=4 → 9.0）→ 2.0 / 11.0
    assert len(mixed) == 2
    assert [r.compress_ms for r in mixed.rows] == [1.172, 1.172]
    assert [r.compress_ms_per_mb for r in mixed.rows] == [4.0, 4.0]
    assert [r.zram_compress_ms for r in mixed.rows] == [2.25, 2.25]
    assert [r.zram_compress_cost_some for r in mixed.rows] == [0.0, 9.0]
    assert [r.sys_psi_some_avg10 for r in mixed.rows] == [2.0, 11.0]
    assert [r.group_compressibility for r in mixed.rows] == [0.5, 0.5]
