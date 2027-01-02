"""整机联动层的代价-收益预设扫描（`memcg_global_cost_benefit.py`）测试（knowledge/04 第 4.10 节）。

覆盖：`run_memcg_global_cost_benefit_scan` 默认两轴（`link.low_kb` × `link.protect_low`）的 4 行账本（走查 AY）、
两条可选整机换出代价轴 `link.compress_ms_per_mb` / `link.swap_cost_some_per_mb` 各自只动哪本账（走查 AZ）、
走查 AL 场景上的 `under_min_*` 行（走查 BA）、`pareto` / `score` 与 `maximize` 方向（走查 BB）、
`find / rows / len / axis_names` 与补齐可选轴的报错（走查 BC）、空轴 / 非法组合校验、确定性与默认
`link=None`（系数 0.0）与 4.9 网格逐指标对齐。

数值全部由 `memcg.py` + `memcg_global.py` + `memcg_global_whatif.py` 的确定性规则手算，不依赖 pytest 以外任何库。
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
    COMPRESS_MS_AXIS,
    DEFAULT_LOW_KB,
    DEFAULT_PROTECT_LOW,
    LOW_KB_AXIS,
    OPTIONAL_AXES,
    PARETO_METRICS,
    PROTECT_LOW_AXIS,
    SWAP_COST_SOME_AXIS,
    MemcgGlobalCostBenefitRow,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import run_memcg_global_grid


# ---------------------------------------------------------------------------
# 走查 AH 的公共场景：bg 受 memory.low（600）保护、fg 可回收（含一个 ACTIVE 成员）
# ---------------------------------------------------------------------------


def _ah_groups():
    return [MemcgGroupConfig("bg", low_kb=600), MemcgGroupConfig("fg")]


def _ah_members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def _ah_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _ah_steps():
    # charge 302 anon 500 → fg usage 900、bg usage 600、宿主 free 300
    return [(0, [MemcgCharge(302, anon_kb=500)])]


# 走查 AL 的公共场景：单组 app、zram 上限只有 100 kB
def _al_groups():
    return [MemcgGroupConfig("app")]


def _al_members():
    return [MemcgMember("app_cache", 101, "app", 500, anon_kb=1_000, state=CACHED)]


def _al_config():
    return MemcgConfig(zram_limit_kb=100, compress_ratio=2.0)


def _al_steps():
    return [(0, [MemcgCharge(101, anon_kb=300)]), (1_000, [])]


def _ay_link():
    return GlobalLinkConfig(
        min_kb=200, low_kb=500, compress_ms_per_mb=4.0, swap_cost_some_per_mb=8.0
    )


def _ay_report():
    return run_memcg_global_cost_benefit_scan(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        low_kb=(400, 500),
        protect_low=(True, False),
        config=_ah_config(),
        link=_ay_link(),
        free_kb=800,
    )


def _az_report():
    return run_memcg_global_cost_benefit_scan(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        low_kb=(500,),
        protect_low=(True,),
        compress_ms_per_mb=(0.0, 4.0),
        swap_cost_some_per_mb=(0.0, 8.0),
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )


# ---------------------------------------------------------------------------
# 常量与走查 AY / AZ / BA
# ---------------------------------------------------------------------------


def test_constants_and_axis_names():
    assert DEFAULT_LOW_KB == (400, 500, 600)
    assert DEFAULT_PROTECT_LOW == (True, False)
    assert (LOW_KB_AXIS, PROTECT_LOW_AXIS) == ("link.low_kb", "link.protect_low")
    assert COMPRESS_MS_AXIS == "link.compress_ms_per_mb"
    assert SWAP_COST_SOME_AXIS == "link.swap_cost_some_per_mb"
    # 7.28 起 6 条；7.31 起末尾再加 3 条 LMKD 轴（见 knowledge/04 4.16），PARETO_METRICS 仍 6 键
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
    assert PARETO_METRICS == (
        "under_min_peak_kb",
        "compress_ms",
        "swap_cost_some",
        "zram_peak_kb",
        "zram_compress_ms",
        "zram_compress_cost_some",
    )


def test_cost_benefit_scan_default_axes_on_ah():
    """走查 AY：走查 AH 上 `link.low_kb` [400, 500] × `link.protect_low` [True, False] 4 行（换出系数 4.0 / 8.0）。"""
    report = _ay_report()
    assert len(report) == 4
    assert report.axis_names == ("link.low_kb", "link.protect_low")
    assert report.low_kb == (400, 500)
    assert report.protect_low == (True, False)
    assert report.compress_ms_per_mb == ()
    assert report.swap_cost_some_per_mb == ()
    assert [(r.low_kb, r.protect_low) for r in report.rows] == [
        (400, True),
        (400, False),
        (500, True),
        (500, False),
    ]
    assert all(isinstance(r, MemcgGlobalCostBenefitRow) for r in report.rows)

    # 换出量 / 空闲 / 受保护组·步 与走查 AR 同口径：点序 = product(low_kb, protect_low)
    assert [r.swapped_kb for r in report.rows] == [199, 199, 300, 399]
    assert [r.free_floor_kb for r in report.rows] == [400, 400, 450, 500]
    assert [r.protected_steps_total for r in report.rows] == [1, 0, 1, 0]
    assert [r.donor_steps_total for r in report.rows] == [1, 1, 1, 2]
    assert [r.zram_peak_kb for r in report.rows] == [99, 99, 150, 199]
    # 文件页阶梯在这份场景里没有可回收页
    assert [r.reclaimed_file_kb for r in report.rows] == [0, 0, 0, 0]
    assert [r.total_reclaimed_kb for r in report.rows] == [199, 199, 300, 399]
    # 单步 kswapd，没有 under_min 缺口
    assert [r.under_min_steps for r in report.rows] == [0, 0, 0, 0]
    assert [r.under_min_peak_kb for r in report.rows] == [0, 0, 0, 0]

    # 换出代价：199 → 0.777 ms / 1.555 点；300 → 1.172 / 2.344；399 → 1.559 / 3.117
    assert [r.compress_ms for r in report.rows] == [0.777, 0.777, 1.172, 1.559]
    assert [r.swap_cost_some for r in report.rows] == [1.555, 1.555, 2.344, 3.117]
    # 整机 some = observe(kswapd) 的 2.0 + add_some(换出代价)；full 恒 0.0
    assert [r.sys_psi_some_avg10 for r in report.rows] == [3.555, 3.555, 4.344, 5.117]
    assert [r.sys_psi_peak_some_avg10 for r in report.rows] == [3.555, 3.555, 4.344, 5.117]
    assert [r.sys_psi_full_avg10 for r in report.rows] == [0.0, 0.0, 0.0, 0.0]
    assert [r.sys_psi_peak_full_avg10 for r in report.rows] == [0.0, 0.0, 0.0, 0.0]
    # 没扫代价轴 → 每行取 base link 的两个系数快照
    assert [r.compress_ms_per_mb for r in report.rows] == [4.0, 4.0, 4.0, 4.0]
    assert [r.swap_cost_some_per_mb for r in report.rows] == [8.0, 8.0, 8.0, 8.0]

    # 两轴都在网格里 → find 直接命中唯一行
    assert report.find(400, True) is report.rows[0]
    assert report.find(400, False) is report.rows[1]
    assert report.find(500, True) is report.rows[2]
    assert report.find(500, False) is report.rows[3]


def test_cost_benefit_optional_cost_axes_on_ah():
    """走查 AZ：走查 AH、low 500 保护开上扫 `link.compress_ms_per_mb` [0.0, 4.0] × `link.swap_cost_some_per_mb` [0.0, 8.0]。"""
    report = _az_report()
    assert len(report) == 4
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.compress_ms_per_mb",
        "link.swap_cost_some_per_mb",
    )
    assert report.compress_ms_per_mb == (0.0, 4.0)
    assert report.swap_cost_some_per_mb == (0.0, 8.0)
    assert [r.low_kb for r in report.rows] == [500, 500, 500, 500]
    assert [r.protect_low for r in report.rows] == [True, True, True, True]
    # 代价轴只是记账口径：四个点的回收行为完全一致（换出 300 / free 450 / zram 150 / 受保护 1）
    assert [r.swapped_kb for r in report.rows] == [300, 300, 300, 300]
    assert [r.free_floor_kb for r in report.rows] == [450, 450, 450, 450]
    assert [r.zram_peak_kb for r in report.rows] == [150, 150, 150, 150]
    assert [r.protected_steps_total for r in report.rows] == [1, 1, 1, 1]
    assert [r.donor_steps_total for r in report.rows] == [1, 1, 1, 1]
    # 点序 = product(compress_ms_per_mb, swap_cost_some_per_mb)：(0,0) (0,8) (4,0) (4,8)
    # compress 轴只动 CPU 耗时账本，不改整机 PSI
    assert [r.compress_ms for r in report.rows] == [0.0, 0.0, 1.172, 1.172]
    # swap_cost_some 轴经 add_some 真正改写整机 some 与峰值（2.0 → 2.0 + 2.344 = 4.344）
    assert [r.swap_cost_some for r in report.rows] == [0.0, 2.344, 0.0, 2.344]
    assert [r.sys_psi_some_avg10 for r in report.rows] == [2.0, 4.344, 2.0, 4.344]
    assert [r.sys_psi_peak_some_avg10 for r in report.rows] == [2.0, 4.344, 2.0, 4.344]
    assert [r.sys_psi_full_avg10 for r in report.rows] == [0.0, 0.0, 0.0, 0.0]
    # 轴快照逐行跟随
    assert [r.compress_ms_per_mb for r in report.rows] == [0.0, 0.0, 4.0, 4.0]
    assert [r.swap_cost_some_per_mb for r in report.rows] == [0.0, 8.0, 0.0, 8.0]

    row = report.find(500, True, compress_ms_per_mb=4.0, swap_cost_some_per_mb=8.0)
    assert (row.compress_ms, row.swap_cost_some, row.sys_psi_some_avg10) == (
        1.172,
        2.344,
        4.344,
    )
    assert report.find(500, True, compress_ms_per_mb=0.0, swap_cost_some_per_mb=8.0) is report.rows[1]


def test_cost_benefit_under_min_rows_on_al():
    """走查 BA：走查 AL（zram 上限 100、2 步）min 300、`link.low_kb` [400, 500] → 两行都带 under_min 缺口。"""
    link = GlobalLinkConfig(
        min_kb=300, low_kb=500, compress_ms_per_mb=4.0, swap_cost_some_per_mb=6.0
    )
    report = run_memcg_global_cost_benefit_scan(
        _al_groups(),
        _al_members,
        _al_steps(),
        low_kb=(400, 500),
        protect_low=(True,),
        config=_al_config(),
        link=link,
        free_kb=400,
    )
    assert len(report) == 2
    assert report.axis_names == ("link.low_kb", "link.protect_low")
    for row, low in zip(report.rows, (400, 500)):
        assert row.low_kb == low
        assert (row.protect_low, row.protected_steps_total) == (True, 0)
        # 步 1：free 100 < min 300 → direct；gap 300 / 400 都大于 zram 可换出的 200 → 只换 200（cost 100）→ free 200
        # 步 2：free 200 < 300 → direct；zram 满换出 0；两步 under_min_kb 都是 300 − 200 = 100
        assert row.free_floor_kb == 200
        assert (row.under_min_steps, row.under_min_peak_kb) == (2, 100)
        assert (row.reclaimed_file_kb, row.swapped_kb, row.total_reclaimed_kb) == (0, 200, 200)
        # 200 kB 换出：compress = round(200 × 4 / 1024, 3) = 0.781；some 代价 = round(200 × 6 / 1024, 3) = 1.172
        assert (row.compress_ms, row.swap_cost_some) == (0.781, 1.172)
        assert (row.zram_peak_kb, row.donor_steps_total) == (100, 1)
        # 步 1：direct 15.0 + 1.172 = 16.172；步 2：direct 连续第 2 步 some 31.172 / full 12.0（换出 0 不再叠加代价）
        assert row.sys_psi_some_avg10 == 31.172
        assert row.sys_psi_full_avg10 == 12.0
        assert row.sys_psi_peak_some_avg10 == 31.172
        assert row.sys_psi_peak_full_avg10 == 12.0
        assert (row.compress_ms_per_mb, row.swap_cost_some_per_mb) == (4.0, 6.0)

    assert report.grid.values("under_min_steps") == [2, 2]
    assert report.grid.values("under_min_peak_kb") == [100, 100]
    assert report.grid.values("first_under_min_step") == [1, 1]
    # 两行默认帕累托向量完全相同（缺口 100 / 压缩 0.781 / some 代价 1.172 / zram 100）→ 只留先出现的 low 400
    assert [r.low_kb for r in report.pareto()] == [400]


# ---------------------------------------------------------------------------
# 走查 BB：pareto / score
# ---------------------------------------------------------------------------


def test_cost_benefit_pareto_and_score():
    """走查 BB：走查 AY 的 4 行上 `pareto`（默认 PARETO_METRICS / 自选指标 + maximize）与 `score`。"""
    report = _ay_report()

    # 默认 PARETO_METRICS = (under_min_peak_kb, compress_ms, swap_cost_some, zram_peak_kb, zram_compress_ms,
    # zram_compress_cost_some)（7.27 补入非线性两键；本报告未配 link.zram_compress，两键恒 0.0 不影响前沿）全部越小越好：
    # (400, True) 的 (0, 0.777, 1.555, 99) 支配其余三点；(400, False) 向量与之相同只留先出现的
    front = report.pareto()
    assert [(r.low_kb, r.protect_low) for r in front] == [(400, True)]

    # 收益指标 free_floor_kb 越大越好：必须标 maximize，否则会被当成「越小越好」
    front2 = report.pareto(("compress_ms", "free_floor_kb"), maximize=("free_floor_kb",))
    assert [(r.low_kb, r.protect_low) for r in front2] == [
        (400, True),
        (500, True),
        (500, False),
    ]
    # 不标 maximize 时 free_floor 越小越好 → (400, True) 支配其余所有点
    front3 = report.pareto(("compress_ms", "free_floor_kb"))
    assert [(r.low_kb, r.protect_low) for r in front3] == [(400, True)]

    # score：zram_peak 99..199（span 100）+ protected 0..1（span 1）× 0.5
    ranked = report.score({"zram_peak_kb": 1.0, "protected_steps_total": 0.5})
    assert [(r.low_kb, r.protect_low, s) for r, s in ranked] == [
        (400, False, 0.0),
        (400, True, 0.5),
        (500, False, 1.0),
        (500, True, 1.01),
    ]
    # 所有行取值相同（under_min_peak_kb 恒 0）→ span 0 → 归一化 0.0，按网格顺序稳定排序
    flat = report.score({"under_min_peak_kb": 1.0})
    assert [(r.low_kb, r.protect_low, s) for r, s in flat] == [
        (400, True, 0.0),
        (400, False, 0.0),
        (500, True, 0.0),
        (500, False, 0.0),
    ]

    with pytest.raises(ValueError, match="未知的 MemcgGlobalCostBenefitRow 指标"):
        report.pareto(["nope"])
    with pytest.raises(ValueError, match="未知的 MemcgGlobalCostBenefitRow 指标"):
        report.score({"nope": 1.0})
    with pytest.raises(ValueError, match="maximize 含有不在 metrics 中的指标"):
        report.pareto(("compress_ms",), maximize=("free_floor_kb",))


# ---------------------------------------------------------------------------
# 走查 BC：find / 行查询与报错
# ---------------------------------------------------------------------------


def test_cost_benefit_find_partial_and_missing():
    """走查 BC：扫了可选代价轴时 `find` 必须给齐才能唯一命中；缺轴 / 无匹配各有报错。"""
    report = _az_report()
    with pytest.raises(ValueError, match="匹配到 4 行，请补全其余轴: compress_ms_per_mb, swap_cost_some_per_mb"):
        report.find(500, True)
    with pytest.raises(ValueError, match="匹配到 2 行，请补全其余轴: swap_cost_some_per_mb"):
        report.find(500, True, compress_ms_per_mb=4.0)
    with pytest.raises(ValueError, match="匹配到 2 行，请补全其余轴: compress_ms_per_mb"):
        report.find(500, True, swap_cost_some_per_mb=8.0)
    with pytest.raises(KeyError, match="没有 low_kb=500, protect_low=True, compress_ms_per_mb=99.0 对应的行"):
        report.find(500, True, compress_ms_per_mb=99.0)
    with pytest.raises(KeyError, match="没有 low_kb=400, protect_low=True 对应的行"):
        report.find(400, True)

    # 底层 grid 仍是 4.9 的 MemcgGlobalWhatIfResult：rows / values 走同一套指标
    rows = report.grid.rows(["global_compress_ms", "free_kb", "sys_psi_some_avg10"])
    assert rows[0] == {
        "link.low_kb": 500,
        "link.protect_low": True,
        "link.compress_ms_per_mb": 0.0,
        "link.swap_cost_some_per_mb": 0.0,
        "global_compress_ms": 0.0,
        "free_kb": 450,
        "sys_psi_some_avg10": 2.0,
    }
    assert rows[3] == {
        "link.low_kb": 500,
        "link.protect_low": True,
        "link.compress_ms_per_mb": 4.0,
        "link.swap_cost_some_per_mb": 8.0,
        "global_compress_ms": 1.172,
        "free_kb": 450,
        "sys_psi_some_avg10": 4.344,
    }
    # 主效应：compress 轴两档各 2 个点，0.0 → 0.0、4.0 → 1.172；swap_cost_some 轴 0.0 → 2.0、8.0 → 4.344
    assert report.grid.marginal("link.compress_ms_per_mb", "global_compress_ms") == {
        0.0: 0.0,
        4.0: 1.172,
    }
    assert report.grid.marginal("link.swap_cost_some_per_mb", "sys_psi_some_avg10") == {
        0.0: 2.0,
        8.0: 4.344,
    }


# ---------------------------------------------------------------------------
# 校验 / 确定性 / 默认 base link
# ---------------------------------------------------------------------------


def test_cost_benefit_validation_errors():
    def _scan(**kwargs):
        params = dict(
            low_kb=(400,),
            protect_low=(True,),
            config=_ah_config(),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=800,
        )
        params.update(kwargs)
        return run_memcg_global_cost_benefit_scan(
            _ah_groups(), _ah_members, _ah_steps(), **params
        )

    with pytest.raises(ValueError, match="low_kb 不能为空"):
        _scan(low_kb=())
    with pytest.raises(ValueError, match="protect_low 不能为空"):
        _scan(protect_low=())
    with pytest.raises(ValueError, match="compress_ms_per_mb 不能为空"):
        _scan(compress_ms_per_mb=())
    with pytest.raises(ValueError, match="swap_cost_some_per_mb 不能为空"):
        _scan(swap_cost_some_per_mb=())

    # 负系数经 apply_global_axes → 参数组合 {...} 非法: compress_ms_per_mb 不能为负
    with pytest.raises(ValueError) as ei:
        _scan(low_kb=(500,), compress_ms_per_mb=(-1.0,))
    assert str(ei.value).startswith(
        "参数组合 {link.low_kb=500, link.protect_low=True, link.compress_ms_per_mb=-1.0} 非法: compress_ms_per_mb 不能为负"
    )
    assert isinstance(ei.value.__cause__, ValueError)

    with pytest.raises(ValueError) as ei2:
        _scan(low_kb=(500,), swap_cost_some_per_mb=(-0.5,))
    assert str(ei2.value) == (
        "参数组合 {link.low_kb=500, link.protect_low=True, link.swap_cost_some_per_mb=-0.5} 非法: swap_cost_some_per_mb 不能为负"
    )

    # 首个点就非法：protect_low=1（非 bool）/ low_kb < base link 的 min_kb
    with pytest.raises(ValueError) as ei3:
        _scan(protect_low=(1,))
    assert str(ei3.value) == (
        "参数组合 {link.low_kb=400, link.protect_low=1} 非法: protect_low 必须是 bool"
    )
    with pytest.raises(ValueError, match="参数组合 .*非法: low_kb 不能小于 min_kb"):
        _scan(low_kb=(100, 500))

    # 点数护栏透传 run_memcg_global_grid
    with pytest.raises(ValueError, match="参数网格共 4 个点，超过 max_points=2"):
        _scan(low_kb=(400, 500), protect_low=(True, False), max_points=2)


def test_cost_benefit_determinism_and_default_base_link():
    def _run():
        return run_memcg_global_cost_benefit_scan(
            _ah_groups(),
            _ah_members,
            _ah_steps(),
            low_kb=(400, 500),
            protect_low=(True, False),
            config=_ah_config(),
            free_kb=800,
        )

    r1 = _run()
    r2 = _run()
    assert r1 == r2
    assert r1.compress_ms_per_mb == ()
    assert r1.swap_cost_some_per_mb == ()
    # 默认 link=None → GlobalLinkConfig()（min 0 / low 0 / 两系数 0.0）：每行代价恒 0、系数快照 0.0
    assert all(r.compress_ms == 0.0 and r.swap_cost_some == 0.0 for r in r1.rows)
    assert all(
        r.compress_ms_per_mb == 0.0 and r.swap_cost_some_per_mb == 0.0 for r in r1.rows
    )
    assert [r.swapped_kb for r in r1.rows] == [199, 199, 300, 399]
    assert [r.sys_psi_some_avg10 for r in r1.rows] == [2.0, 2.0, 2.0, 2.0]

    # 与 4.9 的同参数网格（min 0 / low 轴 400, 500 / protect 轴）逐指标对齐
    ref = run_memcg_global_grid(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        {"link.low_kb": [400, 500], "link.protect_low": [True, False]},
        config=_ah_config(),
        free_kb=800,
    )
    for row, point in zip(r1.rows, ref.points):
        assert row.low_kb == point.params["link.low_kb"]
        assert row.protect_low == point.params["link.protect_low"]
        assert row.free_floor_kb == point.summary["free_floor_kb"]
        assert row.under_min_steps == point.summary["under_min_steps"]
        assert row.under_min_peak_kb == point.summary["under_min_peak_kb"]
        assert row.protected_steps_total == point.summary["protected_steps_total"]
        assert row.reclaimed_file_kb == point.summary["global_reclaimed_file_kb"]
        assert row.swapped_kb == point.summary["global_swapped_kb"]
        assert row.compress_ms == point.summary["global_compress_ms"] == 0.0
        assert row.swap_cost_some == point.summary["global_swap_cost_some"] == 0.0
        assert row.zram_peak_kb == point.summary["zram_peak_kb"]
        assert row.donor_steps_total == point.summary["global_donor_steps_total"]
        assert row.sys_psi_some_avg10 == point.summary["sys_psi_some_avg10"]
        assert row.sys_psi_full_avg10 == point.summary["sys_psi_full_avg10"]
        assert row.sys_psi_peak_some_avg10 == point.summary["sys_psi_peak_some_avg10"]
        assert row.sys_psi_peak_full_avg10 == point.summary["sys_psi_peak_full_avg10"]
        assert row.total_reclaimed_kb == row.reclaimed_file_kb + row.swapped_kb
