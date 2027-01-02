"""整机联动代价-收益预设扫描接入 LMKD 兜底轴 `link.lmkd.*`（knowledge/04 第 4.16 节，7.31）。

覆盖：`run_memcg_global_cost_benefit_scan` 的 3 条新可选轴——`lmkd_min_adj` → `link.lmkd.min_adj`、
`lmkd_kill_timeout_ms` → `link.lmkd.kill_timeout_ms`、`lmkd_kill_heaviest` → `link.lmkd.kill_heaviest`，
以及：常量与规范轴名（`canonical_global_axis_name` 原样回写）、`OPTIONAL_AXES` 6 → 9 条、`PARETO_METRICS` 仍 6 键、
走查 CS（默认扫描快照取 base `link.lmkd` 值 + `link.lmkd=None` 时四键全 0 快照 None）、
走查 CT（CI 底座 `lmkd_kill_timeout_ms` [0, 1000, 2000] 3 行：击杀数 / 阻断 / 缺口 / some / 前沿）、
走查 CU（`lmkd_min_adj` [800, 850] × `lmkd_kill_timeout_ms` [0, 1000] 2×2 + find / score / pareto / pivot / marginal）、
走查 CV（CN 底座 `lmkd_kill_heaviest` [True, False]：1 杀释放 400 vs 3 杀释放 600）、
走查 CW（CN 底座 `lmkd_min_adj` [800, 900, 950] 三轴混合 + 轴顺序 + 950 无候选的缺口与 `no_victim`）、
走查 CX（空轴 / 基准 `link.lmkd=None` 扫 LMKD 轴 / 非法取值 / max_points 护栏 / min_adj [0, 1000] 边界合法值）。

数值全部由 `memcg.py` + `memcg_global.py` + `memcg_global_whatif.py` + `memcg_global_cost_benefit.py`
的确定性规则手算（与 7.29 走查 CI / 7.30 走查 CM ~ CR 同底座），不依赖 pytest 以外任何库。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig
from sysperf.memcg_global_cost_benefit import (
    LMKD_KILL_HEAVIEST_AXIS,
    LMKD_KILL_TIMEOUT_AXIS,
    LMKD_MIN_ADJ_AXIS,
    OPTIONAL_AXES,
    PARETO_METRICS,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import canonical_global_axis_name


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


def _ci_link(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True):
    """CI 底座 link：min 200 / low 500，lmkd 默认 min_adj 800 / timeout 1000 / 重的先杀。"""
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(
            min_adj=min_adj,
            kill_timeout_ms=kill_timeout_ms,
            kill_heaviest=kill_heaviest,
        ),
    )


# ---------------------------------------------------------------------------
# CN 底座（7.30 走查 CN）：三个 adj 900 的候选，体重 100 / 100 / 400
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
            min_adj=min_adj,
            kill_timeout_ms=kill_timeout_ms,
            kill_heaviest=kill_heaviest,
        ),
    )


# ---------------------------------------------------------------------------
# 常量、规范轴名、OPTIONAL_AXES、PARETO_METRICS
# ---------------------------------------------------------------------------


def test_lmkd_axis_constants_and_canonical_names():
    """3 条新轴的常量写法就是 `memcg_global_whatif.canonical_global_axis_name` 的规范名。"""
    assert LMKD_MIN_ADJ_AXIS == "link.lmkd.min_adj"
    assert LMKD_KILL_TIMEOUT_AXIS == "link.lmkd.kill_timeout_ms"
    assert LMKD_KILL_HEAVIEST_AXIS == "link.lmkd.kill_heaviest"
    for name in (LMKD_MIN_ADJ_AXIS, LMKD_KILL_TIMEOUT_AXIS, LMKD_KILL_HEAVIEST_AXIS):
        assert canonical_global_axis_name(name) == name
    # OPTIONAL_AXES 6 → 9 条（3 条 LMKD 轴追加在末尾，`find` 的补全提示按此顺序）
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
    # 默认帕累托指标 7.31 不变（仍 6 键；LMKD 四键要显式传 metrics=）
    assert PARETO_METRICS == (
        "under_min_peak_kb",
        "compress_ms",
        "swap_cost_some",
        "zram_peak_kb",
        "zram_compress_ms",
        "zram_compress_cost_some",
    )


# ---------------------------------------------------------------------------
# 走查 CS：默认扫描（不扫 LMKD 轴）的快照与 lmkd=None 零值基线
# ---------------------------------------------------------------------------


def test_walkthrough_cs_default_scan_snapshot_and_lmkd_none():
    """走查 CS：CI 底座上 `low_kb (500,) × protect_low (True,)` 不扫 LMKD 轴 → 快照取 base `link.lmkd`
    （800 / 1000 / True）、报告层 3 条 LMKD 轴属性为空；`link.lmkd=None` 时快照 None、四键全 0。"""
    report = run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )
    assert len(report) == 1
    assert report.axis_names == ("link.low_kb", "link.protect_low")
    # 没扫 LMKD 轴 → 报告层 3 条新轴属性为空
    assert report.lmkd_min_adj == ()
    assert report.lmkd_kill_timeout_ms == ()
    assert report.lmkd_kill_heaviest == ()

    row = report.rows[0]
    # 行快照：配了 lmkd 没扫 → 取 base 值
    assert (row.lmkd_min_adj, row.lmkd_kill_timeout_ms, row.lmkd_kill_heaviest) == (
        800,
        1000,
        True,
    )
    # LMKD 兜底账本（= 7.29 走查 CI / 7.30 CO timeout 1000）
    assert row.lmkd_kills == 2
    assert row.lmkd_blocked_steps == 2
    assert row.lmkd_blocked_kill_timeout == 2
    assert row.lmkd_blocked_no_victim == 0
    # 收益 / 回收 / 代价侧逐字段（CI 底座无可回收文件页、zram 上限 0、系数 0.0）
    assert row.free_floor_kb == 100
    assert row.under_min_steps == 2
    assert row.under_min_peak_kb == 100
    assert row.protected_steps_total == 0
    assert row.reclaimed_file_kb == 0
    assert row.swapped_kb == 0
    assert row.total_reclaimed_kb == 0
    assert row.compress_ms == 0.0
    assert row.swap_cost_some == 0.0
    assert row.zram_peak_kb == 0
    assert row.donor_steps_total == 0
    assert row.sys_psi_some_avg10 == 14.4
    assert row.sys_psi_full_avg10 == 4.8
    assert row.sys_psi_peak_some_avg10 == 36.0
    assert row.sys_psi_peak_full_avg10 == 12.0
    assert row.zram_compress_ms == 0.0
    assert row.zram_compress_cost_some == 0.0
    # 未配 zram_compress / 未指定 compressibility_group → 旧快照 None
    assert row.zram_compress_ms_per_mb is None
    assert row.zram_compress_incompressible_ms_per_mb is None
    assert row.zram_compress_some_per_compress_ms is None
    assert row.group_compressibility is None
    # 旧快照取 base link（系数 0.0）
    assert row.compress_ms_per_mb == 0.0
    assert row.swap_cost_some_per_mb == 0.0

    assert report.find(500, True) is row

    # (b) 基准 link.lmkd=None：快照 None、LMKD 四键全 0，其余按旧口径（3 步连续 direct → some 45.0 / full 24.0）
    report_none = run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        config=_ci_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=200,
    )
    assert len(report_none) == 1
    row_none = report_none.rows[0]
    assert (
        row_none.lmkd_min_adj,
        row_none.lmkd_kill_timeout_ms,
        row_none.lmkd_kill_heaviest,
    ) == (None, None, None)
    assert row_none.lmkd_kills == 0
    assert row_none.lmkd_blocked_steps == 0
    assert row_none.lmkd_blocked_kill_timeout == 0
    assert row_none.lmkd_blocked_no_victim == 0
    assert row_none.free_floor_kb == 0
    assert row_none.under_min_steps == 3
    assert row_none.under_min_peak_kb == 200
    assert row_none.sys_psi_some_avg10 == 45.0
    assert row_none.sys_psi_full_avg10 == 24.0
    assert row_none.sys_psi_peak_some_avg10 == 45.0
    assert row_none.sys_psi_peak_full_avg10 == 24.0
    assert report_none.find(500, True) is row_none


# ---------------------------------------------------------------------------
# 走查 CT：CI 底座上 lmkd_kill_timeout_ms [0, 1000, 2000]
# ---------------------------------------------------------------------------


def _ct_scan():
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_kill_timeout_ms=(0, 1000, 2000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def test_walkthrough_ct_kill_timeout_axis_ledger():
    """走查 CT：CI 底座上 `lmkd_kill_timeout_ms` [0, 1000, 2000] 3 行——无冷却同一步连杀补满（some 6.4 / 无缺口）、
    1000 = 7.29 CI（some 14.4 / full 4.8 / 缺口 100 两步）、2000 冷却挡三步（只杀 1 个 / some 36.0 / full 12.0 / 缺口 3 步）。"""
    report = _ct_scan()
    assert len(report) == 3
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.kill_timeout_ms",
    )
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert report.lmkd_min_adj == ()
    assert report.lmkd_kill_heaviest == ()

    rows = report.rows
    # 每行快照：扫了 timeout → 取本点值；min_adj / kill_heaviest 未扫 → 取 base 值
    assert [r.lmkd_kill_timeout_ms for r in rows] == [0, 1000, 2000]
    assert [r.lmkd_min_adj for r in rows] == [800, 800, 800]
    assert [r.lmkd_kill_heaviest for r in rows] == [True, True, True]
    # LMKD 兜底账本
    assert [r.lmkd_kills for r in rows] == [2, 2, 1]
    assert [r.lmkd_blocked_steps for r in rows] == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rows] == [0, 2, 3]
    assert [r.lmkd_blocked_no_victim for r in rows] == [0, 0, 0]
    # 收益 / 代价侧
    assert [r.under_min_steps for r in rows] == [0, 2, 3]
    assert [r.under_min_peak_kb for r in rows] == [0, 100, 100]
    assert [r.free_floor_kb for r in rows] == [200, 100, 100]
    assert [r.sys_psi_some_avg10 for r in rows] == [6.4, 14.4, 36.0]
    assert [r.sys_psi_full_avg10 for r in rows] == [0.0, 4.8, 12.0]
    assert [r.sys_psi_peak_some_avg10 for r in rows] == [15.0, 36.0, 36.0]
    assert [r.sys_psi_peak_full_avg10 for r in rows] == [0.0, 12.0, 12.0]
    assert [r.protected_steps_total for r in rows] == [0, 0, 0]
    assert [r.reclaimed_file_kb for r in rows] == [0, 0, 0]
    assert [r.swapped_kb for r in rows] == [0, 0, 0]
    assert [r.compress_ms for r in rows] == [0.0, 0.0, 0.0]
    assert [r.swap_cost_some for r in rows] == [0.0, 0.0, 0.0]
    assert [r.zram_peak_kb for r in rows] == [0, 0, 0]
    assert [r.donor_steps_total for r in rows] == [0, 0, 0]
    assert [r.zram_compress_ms for r in rows] == [0.0, 0.0, 0.0]
    assert [r.zram_compress_cost_some for r in rows] == [0.0, 0.0, 0.0]
    # 每行 blocked = kill_timeout + no_victim
    assert all(
        r.lmkd_blocked_steps == r.lmkd_blocked_kill_timeout + r.lmkd_blocked_no_victim
        for r in rows
    )

    # 默认 6 键前沿：timeout 0 行（under_min_peak 0 / 其余代价同为 0）严格支配另两行
    assert report.pareto() == [rows[0]]
    # 自定义前沿（把 LMKD 两键放进前沿）：timeout 0（杀 2 / 无阻断）与 timeout 2000（只杀 1 / 阻断 3 / 缺口 100）两端
    assert report.pareto(("under_min_peak_kb", "lmkd_kills", "lmkd_blocked_steps")) == [
        rows[0],
        rows[2],
    ]
    # 加权评分：kills 归一化 [1, 1, 0]，blocked 归一化 [0, 2/3, 1] → [1.0, 1.666667, 1.0] 稳定排序
    ranked = report.score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})
    assert [(r, s) for r, s in ranked] == [
        (rows[0], 1.0),
        (rows[2], 1.0),
        (rows[1], 1.666667),
    ]
    assert report.find(500, True, lmkd_kill_timeout_ms=2000) is rows[2]
    assert report.find(500, True, lmkd_kill_timeout_ms=1000) is rows[1]


# ---------------------------------------------------------------------------
# 走查 CU：min_adj × kill_timeout_ms 2×2 + 查询层
# ---------------------------------------------------------------------------


def _cu_scan():
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_min_adj=(800, 850),
        lmkd_kill_timeout_ms=(0, 1000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def test_walkthrough_cu_mixed_grid_and_queries():
    """走查 CU：CI 底座 `lmkd_min_adj` [800, 850] × `lmkd_kill_timeout_ms` [0, 1000] 2×2（与 7.30 CP 同点序）：
    `(800, 0)` 连杀补满、`(800, 1000)` 冷却挡两步、`(850, 0)` 无冷却但 3 步无候选、`(850, 1000)` 冷却挡两步后退化为无候选。"""
    report = _cu_scan()
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.min_adj",
        "link.lmkd.kill_timeout_ms",
    )
    assert len(report) == 4
    assert report.lmkd_min_adj == (800, 850)
    assert report.lmkd_kill_timeout_ms == (0, 1000)
    assert report.lmkd_kill_heaviest == ()

    rows = report.rows
    assert [(r.lmkd_min_adj, r.lmkd_kill_timeout_ms) for r in rows] == [
        (800, 0),
        (800, 1000),
        (850, 0),
        (850, 1000),
    ]
    assert [r.lmkd_kill_heaviest for r in rows] == [True, True, True, True]
    assert [r.lmkd_kills for r in rows] == [2, 2, 1, 1]
    assert [r.lmkd_blocked_steps for r in rows] == [0, 2, 3, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rows] == [0, 2, 0, 2]
    assert [r.lmkd_blocked_no_victim for r in rows] == [0, 0, 3, 1]
    assert [r.under_min_steps for r in rows] == [0, 2, 3, 3]
    assert [r.under_min_peak_kb for r in rows] == [0, 100, 100, 100]
    assert [r.free_floor_kb for r in rows] == [200, 100, 100, 100]
    assert [r.sys_psi_some_avg10 for r in rows] == [6.4, 14.4, 36.0, 36.0]
    assert [r.sys_psi_full_avg10 for r in rows] == [0.0, 4.8, 12.0, 12.0]
    assert [r.sys_psi_peak_some_avg10 for r in rows] == [15.0, 36.0, 36.0, 36.0]
    assert [r.sys_psi_peak_full_avg10 for r in rows] == [0.0, 12.0, 12.0, 12.0]
    assert all(
        r.lmkd_blocked_steps == r.lmkd_blocked_kill_timeout + r.lmkd_blocked_no_victim
        for r in rows
    )

    # 自定义前沿（LMKD 三指标 + some 峰值）：点 1 被点 0 支配；点 3 与点 2 同向量只留先出现的点 2
    front = report.pareto(
        (
            "lmkd_kills",
            "lmkd_blocked_steps",
            "under_min_steps",
            "sys_psi_some_avg10",
            "sys_psi_peak_some_avg10",
        )
    )
    assert front == [rows[0], rows[2]]
    # 加权评分：kills 归一化 [1, 1, 0, 0]、blocked 归一化 [0, 2/3, 1, 1]；1.5 × 2/3 = 1.0 → 点 1 为 2.0
    ranked = report.score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.5})
    assert [(r, s) for r, s in ranked] == [
        (rows[0], 1.0),
        (rows[2], 1.5),
        (rows[3], 1.5),
        (rows[1], 2.0),
    ]
    # 行指标也进了 `_row_summary`（score / pareto 可读 lmkd_blocked_kill_timeout 等）：[0, 2, 0, 2] 归一化 [0, 1, 0, 1]
    ranked2 = report.score({"lmkd_blocked_kill_timeout": 1.0})
    assert [(r, s) for r, s in ranked2] == [
        (rows[0], 0.0),
        (rows[2], 0.0),
        (rows[1], 1.0),
        (rows[3], 1.0),
    ]

    # find：给全两轴唯一命中；只给 min_adj 报补全提示（OPTIONAL_AXES 末尾 3 条之一）；无匹配 KeyError
    assert report.find(500, True, lmkd_min_adj=850, lmkd_kill_timeout_ms=0) is rows[2]
    with pytest.raises(ValueError) as exc:
        report.find(500, True, lmkd_min_adj=800)
    assert str(exc.value) == (
        "参数 {'low_kb': 500, 'protect_low': True, 'lmkd_min_adj': 800} "
        "匹配到 2 行，请补全其余轴: lmkd_kill_timeout_ms"
    )
    with pytest.raises(KeyError):
        report.find(500, True, lmkd_min_adj=999, lmkd_kill_timeout_ms=0)

    # 底层 grid 的查询层（规范轴名 + 扁平化指标）
    assert report.grid.marginal("link.lmkd.min_adj", "lmkd_kills") == {
        800: 2.0,
        850: 1.0,
    }
    assert report.grid.pivot(
        "link.lmkd.min_adj", "link.lmkd.kill_timeout_ms", "lmkd_kills"
    ) == {
        (800, 0): 2.0,
        (800, 1000): 2.0,
        (850, 0): 1.0,
        (850, 1000): 1.0,
    }
    assert report.grid.values("lmkd_kills") == [2, 2, 1, 1]
    assert report.grid.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 3, 1]


# ---------------------------------------------------------------------------
# 走查 CV：CN 底座上 lmkd_kill_heaviest [True, False]
# ---------------------------------------------------------------------------


def _cv_scan():
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _cn_members,
        _cn_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_kill_heaviest=(True, False),
        config=_ci_config(),
        link=_cn_link(),
        free_kb=500,
    )


def test_walkthrough_cv_kill_heaviest_axis():
    """走查 CV：CN 底座（l1 / l2 / h 各 adj 900、anon 100 / 100 / 400，top ACTIVE，free 500，min 300，timeout 0）
    `lmkd_kill_heaviest` [True, False]：True 一刀杀最重的 h(303) 释放 400 → free 400；False 按 pid 升序 301 → 302 → 303
    连杀 3 个释放 600 → free 600（some 15.0 → 6.0 → 2.4 → 0.96）。"""
    report = _cv_scan()
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.kill_heaviest",
    )
    assert len(report) == 2
    assert report.lmkd_kill_heaviest == (True, False)
    assert report.lmkd_min_adj == ()
    assert report.lmkd_kill_timeout_ms == ()

    rows = report.rows
    assert [r.lmkd_kill_heaviest for r in rows] == [True, False]
    # 未扫的 min_adj / kill_timeout_ms 取 base 值（900 / 0）
    assert [r.lmkd_min_adj for r in rows] == [900, 900]
    assert [r.lmkd_kill_timeout_ms for r in rows] == [0, 0]
    assert [r.lmkd_kills for r in rows] == [1, 3]
    assert [r.lmkd_blocked_steps for r in rows] == [0, 0]
    assert [r.lmkd_blocked_kill_timeout for r in rows] == [0, 0]
    assert [r.lmkd_blocked_no_victim for r in rows] == [0, 0]
    assert [r.under_min_steps for r in rows] == [0, 0]
    assert [r.under_min_peak_kb for r in rows] == [0, 0]
    assert [r.free_floor_kb for r in rows] == [400, 600]
    assert [r.sys_psi_some_avg10 for r in rows] == [6.0, 0.96]
    assert [r.sys_psi_full_avg10 for r in rows] == [0.0, 0.0]
    assert [r.sys_psi_peak_some_avg10 for r in rows] == [15.0, 15.0]
    assert [r.sys_psi_peak_full_avg10 for r in rows] == [0.0, 0.0]
    assert [r.protected_steps_total for r in rows] == [0, 0]
    assert [r.reclaimed_file_kb for r in rows] == [0, 0]
    assert [r.swapped_kb for r in rows] == [0, 0]
    assert [r.compress_ms for r in rows] == [0.0, 0.0]
    assert [r.zram_peak_kb for r in rows] == [0, 0]
    assert [r.donor_steps_total for r in rows] == [0, 0]
    # 默认 6 键前沿：两行向量相同（(0, 0.0, 0.0, 0, 0.0, 0.0)）→ 只留先出现的 True
    assert report.pareto() == [rows[0]]
    # 自定义前沿（击杀数 + 末态 some）：True 少杀（1 vs 3）但末态 some 更高（6.0 vs 0.96）→ 两端都留在前沿
    assert report.pareto(("lmkd_kills", "sys_psi_some_avg10")) == [rows[0], rows[1]]
    assert report.find(500, True, lmkd_kill_heaviest=True) is rows[0]
    assert report.find(500, True, lmkd_kill_heaviest=False) is rows[1]


# ---------------------------------------------------------------------------
# 走查 CW：CN 底座上 lmkd_min_adj [800, 900, 950]（三轴混合 + 轴顺序）
# ---------------------------------------------------------------------------


def test_walkthrough_cw_min_adj_axis_and_axis_order():
    """走查 CW：CN 底座上 `lmkd_min_adj` [800, 900, 950]（同时带单值 `lmkd_kill_timeout_ms=(0,)` /
    `lmkd_kill_heaviest=(True,)`）→ 轴顺序固定 5 轴；800 / 900 杀最重的 h（1 杀 / free 400 / some 6.0），
    950 没有 `adj >= 950` 的候选 → `no_victim` 1 步、缺口 300、free 0、some 15.0。"""
    report = run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _cn_members,
        _cn_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_min_adj=(800, 900, 950),
        lmkd_kill_timeout_ms=(0,),
        lmkd_kill_heaviest=(True,),
        config=_ci_config(),
        link=_cn_link(),
        free_kb=500,
    )
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.min_adj",
        "link.lmkd.kill_timeout_ms",
        "link.lmkd.kill_heaviest",
    )
    assert len(report) == 3
    assert report.lmkd_min_adj == (800, 900, 950)
    assert report.lmkd_kill_timeout_ms == (0,)
    assert report.lmkd_kill_heaviest == (True,)

    rows = report.rows
    assert [r.lmkd_min_adj for r in rows] == [800, 900, 950]
    assert [r.lmkd_kill_timeout_ms for r in rows] == [0, 0, 0]
    assert [r.lmkd_kill_heaviest for r in rows] == [True, True, True]
    assert [r.lmkd_kills for r in rows] == [1, 1, 0]
    assert [r.lmkd_blocked_steps for r in rows] == [0, 0, 1]
    assert [r.lmkd_blocked_kill_timeout for r in rows] == [0, 0, 0]
    assert [r.lmkd_blocked_no_victim for r in rows] == [0, 0, 1]
    assert [r.under_min_steps for r in rows] == [0, 0, 1]
    assert [r.under_min_peak_kb for r in rows] == [0, 0, 300]
    assert [r.free_floor_kb for r in rows] == [400, 400, 0]
    assert [r.sys_psi_some_avg10 for r in rows] == [6.0, 6.0, 15.0]
    assert [r.sys_psi_full_avg10 for r in rows] == [0.0, 0.0, 0.0]
    assert [r.sys_psi_peak_some_avg10 for r in rows] == [15.0, 15.0, 15.0]
    assert [r.sys_psi_peak_full_avg10 for r in rows] == [0.0, 0.0, 0.0]

    # 默认 6 键前沿：800 行支配 900（向量相同只留先出现）与 950（缺口 300 > 0）
    assert report.pareto() == [rows[0]]
    # 自定义前沿（LMKD 三键）：800 / 900 同向量只留 800；950 击杀 0 但 blocked 1 / 缺口 300 → 两端都在前沿
    assert report.pareto(("lmkd_kills", "lmkd_blocked_steps", "under_min_peak_kb")) == [
        rows[0],
        rows[2],
    ]
    assert (
        report.find(
            500, True, lmkd_min_adj=950, lmkd_kill_timeout_ms=0, lmkd_kill_heaviest=True
        )
        is rows[2]
    )


# ---------------------------------------------------------------------------
# 走查 CX：空轴 / 基准 lmkd=None / 非法取值 / max_points / min_adj 边界合法值
# ---------------------------------------------------------------------------


def test_walkthrough_cx_scan_validation_and_guards():
    # (a) 空轴 → ValueError("<名> 不能为空")
    for kwarg in ("lmkd_min_adj", "lmkd_kill_timeout_ms", "lmkd_kill_heaviest"):
        with pytest.raises(ValueError) as exc:
            run_memcg_global_cost_benefit_scan(
                _ci_groups(),
                _ci_members,
                _ci_steps(),
                low_kb=(500,),
                protect_low=(True,),
                config=_ci_config(),
                link=_ci_link(),
                free_kb=200,
                **{kwarg: ()},
            )
        assert str(exc.value) == f"{kwarg} 不能为空"

    # (b) 基准 link.lmkd=None：扫任一 LMKD 轴 → 网格首个点包装成「参数组合 {...} 非法: ...」
    plain = GlobalLinkConfig(min_kb=200, low_kb=500)
    for kwarg, value, axis in (
        ("lmkd_min_adj", 900, "link.lmkd.min_adj"),
        ("lmkd_kill_timeout_ms", 0, "link.lmkd.kill_timeout_ms"),
        ("lmkd_kill_heaviest", False, "link.lmkd.kill_heaviest"),
    ):
        with pytest.raises(ValueError) as exc:
            run_memcg_global_cost_benefit_scan(
                _ci_groups(),
                _ci_members,
                _ci_steps(),
                low_kb=(500,),
                protect_low=(True,),
                config=_ci_config(),
                link=plain,
                free_kb=200,
                **{kwarg: (value,)},
            )
        assert str(exc.value) == (
            f"参数组合 {{link.low_kb=500, link.protect_low=True, {axis}={value!r}}} 非法: "
            "link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）"
        )
        assert isinstance(exc.value.__cause__, ValueError)
        assert str(exc.value.__cause__) == (
            "link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）"
        )

    # (c) 基准 lmkd 已配（CI：min_adj 800 / timeout 1000）：三类非法取值逐个被 validate_link_lmkd_config 拦截
    for kwarg, value, axis, reason in (
        ("lmkd_min_adj", 1001, "link.lmkd.min_adj", "min_adj 必须在 [0, 1000] 之间"),
        ("lmkd_min_adj", -1, "link.lmkd.min_adj", "min_adj 必须在 [0, 1000] 之间"),
        (
            "lmkd_kill_timeout_ms",
            -1,
            "link.lmkd.kill_timeout_ms",
            "kill_timeout_ms 不能为负",
        ),
        ("lmkd_kill_heaviest", 1, "link.lmkd.kill_heaviest", "kill_heaviest 必须是 bool"),
    ):
        with pytest.raises(ValueError) as exc:
            run_memcg_global_cost_benefit_scan(
                _ci_groups(),
                _ci_members,
                _ci_steps(),
                low_kb=(500,),
                protect_low=(True,),
                config=_ci_config(),
                link=_ci_link(),
                free_kb=200,
                **{kwarg: (value,)},
            )
        assert str(exc.value) == (
            f"参数组合 {{link.low_kb=500, link.protect_low=True, {axis}={value!r}}} 非法: {reason}"
        )

    # (d) max_points 护栏：1 × 1 × 2 × 2 × 2 = 8 点 > 6
    with pytest.raises(ValueError) as exc:
        run_memcg_global_cost_benefit_scan(
            _ci_groups(),
            _ci_members,
            _ci_steps(),
            low_kb=(500,),
            protect_low=(True,),
            lmkd_min_adj=(800, 850),
            lmkd_kill_timeout_ms=(0, 1000),
            lmkd_kill_heaviest=(True, False),
            config=_ci_config(),
            link=_ci_link(),
            free_kb=200,
            max_points=6,
        )
    assert str(exc.value) == "参数网格共 8 个点，超过 max_points=6"

    # (e) min_adj 边界合法值 0 / 1000：
    #   0 → 与 800 同口径杀 v1 / v2（先比 adj；top 的 adj 0 排在后面）→ kills 2 / blocked 2 / 缺口两步 / some 14.4
    #   1000 → 没有 adj >= 1000 的成员：3 步全 no_victim、没有击杀、free 0、缺口 200 三步、some 45.0 / full 24.0
    report = run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_min_adj=(0, 1000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )
    rows = report.rows
    assert [r.lmkd_min_adj for r in rows] == [0, 1000]
    assert [r.lmkd_kill_timeout_ms for r in rows] == [1000, 1000]
    assert [r.lmkd_kill_heaviest for r in rows] == [True, True]
    assert [r.lmkd_kills for r in rows] == [2, 0]
    assert [r.lmkd_blocked_steps for r in rows] == [2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rows] == [2, 0]
    assert [r.lmkd_blocked_no_victim for r in rows] == [0, 3]
    assert [r.under_min_steps for r in rows] == [2, 3]
    assert [r.under_min_peak_kb for r in rows] == [100, 200]
    assert [r.free_floor_kb for r in rows] == [100, 0]
    assert [r.sys_psi_some_avg10 for r in rows] == [14.4, 45.0]
    assert [r.sys_psi_full_avg10 for r in rows] == [4.8, 24.0]
    assert [r.sys_psi_peak_some_avg10 for r in rows] == [36.0, 45.0]
    assert [r.sys_psi_peak_full_avg10 for r in rows] == [12.0, 24.0]
