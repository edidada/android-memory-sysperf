"""整机联动跨点视图的 LMKD 阻断原因分布与归属（knowledge/04 第 4.20 节，7.35）。

覆盖：`memcg_global_whatif` 新增的模块级纯函数 `aggregate_blocked_reasons(point_blocked)`、常量
`BLOCKED_BY_REASON_KEYS` / `BLOCKED_REASON_ROW_KEYS`、`MemcgGlobalWhatIfResult.blocked_reasons()` /
`blocked_reason_attribution()`，以及 `memcg_global_cost_benefit` 报告的 `MemcgGlobalCostBenefitReport.blocked_reasons()` /
`blocked_reason_attribution()`：

- 走查 DR：what-if 2×2 网格（走查 CP / CU：`min_adj [800, 850] × kill_timeout_ms [0, 1000]`）的 `blocked_reasons()`
  与 `blocked_reason_attribution()`：原因首次出现顺序、`steps / points / max_per_point / share`、归属行点序 + 原因序、
  与扁平化列对账、副本隔离；
- 走查 DS：what-if `min_adj [750, 800, 850]`（走查 CM 网格）的 share 四舍五入（6/7、1/7）与子网格上的阻断视图
  （`subset(min_adj=850)` → 2/3、1/3；`subset(min_adj=750)` → 1.0）；
- 走查 DT：零阻断基线——CN 底座 `kill_heaviest [True, False]`（走查 CN / CZ / DH 网格）与 `lmkd=None` 的 what-if；
- 走查 DU：代价-收益报告（走查 DI 3 行）的 `blocked_reasons()` / `blocked_reason_attribution()`、与 `grid` 同名视图对照、
  子报告过滤（`subset(lmkd_kill_timeout_ms=...)` / 全保留）、`pareto / score / detail_rows()` 不变；
- 走查 DV：代价-收益 `lmkd=None` 基线报告（走查 DJ）的空阻断视图；
- 走查 DW：模块级纯函数 `aggregate_blocked_reasons`（多原因 / 忽略 <= 0 / 首次出现顺序 / 生成器入参 / 空输入 / 副本隔离）。

数值全部由 `memcg_global_whatif.py` / `memcg_global_cost_benefit.py` 的确定性规则手算（与 7.29 走查 CI / 7.30 走查 CM ~ CP /
7.32 走查 DA ~ DC / 7.33 走查 DF ~ DI / 7.34 走查 DL ~ DQ 同底座），不依赖 pytest 以外任何库。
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
    GlobalLinkConfig,
    LinkLmkdConfig,
)
from sysperf.memcg_global_cost_benefit import (
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import (
    BLOCKED_BY_REASON_KEYS,
    BLOCKED_REASON_ROW_KEYS,
    aggregate_blocked_reasons,
    run_memcg_global_grid,
)


# ---------------------------------------------------------------------------
# 公共底座：7.29 走查 CI（单组 app；v1 adj 900 / v2 adj 800 各 anon 100；top ACTIVE 0 kB）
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


def _cp_scan():
    """走查 CP / CU / DR 的 2×2 网格：min_adj [800, 850] × kill_timeout_ms [0, 1000]（点序 (800,0)(800,1000)(850,0)(850,1000)）。"""
    return _run({"link.lmkd.min_adj": [800, 850], "link.lmkd.kill_timeout_ms": [0, 1000]})


def _cm_scan():
    """走查 CM / DS 的单轴网格：min_adj [750, 800, 850]（kill_timeout_ms 取底座 1000）。"""
    return _run({"link.lmkd.min_adj": [750, 800, 850]})


# ---------------------------------------------------------------------------
# CN 底座（7.30 走查 CN / 7.32 走查 CZ / 7.33 走查 DH / 本轮 DT）：三个 adj 900 的候选，体重 100 / 100 / 400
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


def _cn_scan():
    return run_memcg_global_grid(
        _ci_groups(),
        _cn_members,
        _cn_steps(),
        {"link.lmkd.kill_heaviest": [True, False]},
        config=_ci_config(),
        link=_cn_link(),
        free_kb=500,
    )


# ---------------------------------------------------------------------------
# 代价-收益报告底座（走查 CT / DI / DC / DU）：low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000)
# ---------------------------------------------------------------------------


def _ct_report():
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


def _plain_report():
    """走查 DJ / DV 的 lmkd=None 基线报告：只有 low (500,) × protect (True,) 两轴 1 行。"""
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        config=_ci_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=200,
    )


# ---------------------------------------------------------------------------
# 期望值构造器
# ---------------------------------------------------------------------------

_REPORT_PARAM_KEYS = (
    "low_kb",
    "protect_low",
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


def _reason_entry(reason, steps, points, max_per_point, share):
    """与 `aggregate_blocked_reasons` 条目同键序（`BLOCKED_BY_REASON_KEYS`）的期望字典。"""
    return {
        "reason": reason,
        "steps": steps,
        "points": points,
        "max_per_point": max_per_point,
        "share": share,
    }


def _whatif_blocked_row(reason, blocked_steps, **point_params):
    """what-if `blocked_reason_attribution()` 的期望行：点参数在前、`BLOCKED_REASON_ROW_KEYS` 2 键在后。"""
    row = dict(point_params)
    row["reason"] = reason
    row["blocked_steps"] = blocked_steps
    return row


def _report_blocked_row(kill_timeout_ms, reason, blocked_steps):
    """代价-收益报告 `blocked_reason_attribution()` 的期望行：11 个行参数快照 + 归属 2 键。"""
    row = {
        "low_kb": 500,
        "protect_low": True,
        "compress_ms_per_mb": 0.0,
        "swap_cost_some_per_mb": 0.0,
        "zram_compress_ms_per_mb": None,
        "zram_compress_incompressible_ms_per_mb": None,
        "zram_compress_some_per_compress_ms": None,
        "group_compressibility": None,
        "lmkd_min_adj": 800,
        "lmkd_kill_timeout_ms": kill_timeout_ms,
        "lmkd_kill_heaviest": True,
    }
    row["reason"] = reason
    row["blocked_steps"] = blocked_steps
    return row


# ---------------------------------------------------------------------------
# 走查 DR：what-if 2×2 网格的阻断原因聚合与归属
# ---------------------------------------------------------------------------


def test_blocked_reasons_whatif_cp_grid():
    """走查 DR：CP 2×2 网格全网格阻断聚合 / 归属 / 对账 / 副本隔离。"""
    res = _cp_scan()
    assert res.axis_names == ("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms")
    assert len(res) == 4
    # 底座口径：点序 (800,0)(800,1000)(850,0)(850,1000)
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [0, 2, 0, 2]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 3, 1]
    assert res.blocked_reason_counts({"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000}) == {
        "kill_timeout": 2,
        "no_victim": 1,
    }

    agg = res.blocked_reasons()
    # 原因外层键序 = 网格里首次出现的先后：p1 (800,1000) 先见 kill_timeout，p2 (850,0) 再见 no_victim
    assert list(agg.keys()) == ["kill_timeout", "no_victim"]
    assert agg == {
        "kill_timeout": _reason_entry("kill_timeout", 4, 2, 2, 0.5),
        "no_victim": _reason_entry("no_victim", 4, 2, 3, 0.5),
    }
    for entry in agg.values():
        assert list(entry.keys()) == list(BLOCKED_BY_REASON_KEYS)
    assert round(agg["kill_timeout"]["share"] + agg["no_victim"]["share"], 6) == 1.0

    attr = res.blocked_reason_attribution()
    assert attr == [
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000}),
        _whatif_blocked_row("no_victim", 3, **{"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 0}),
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000}),
        _whatif_blocked_row("no_victim", 1, **{"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000}),
    ]
    for row in attr:
        assert list(row.keys()) == [
            "link.lmkd.min_adj",
            "link.lmkd.kill_timeout_ms",
            *BLOCKED_REASON_ROW_KEYS,
        ]
    # 点 3 (850,1000) 内原因顺序 = 首次被挡的步序：步 1 冷却挡（kill_timeout）先、步 3 没候选（no_victim）后
    p3_rows = [r for r in attr if r["link.lmkd.min_adj"] == 850 and r["link.lmkd.kill_timeout_ms"] == 1000]
    assert [r["reason"] for r in p3_rows] == ["kill_timeout", "no_victim"]
    assert [r["blocked_steps"] for r in p3_rows] == [2, 1]
    # 按原因过滤派生：kill_timeout 在哪些点被挡
    kt_rows = [r for r in attr if r["reason"] == "kill_timeout"]
    assert [r["link.lmkd.min_adj"] for r in kt_rows] == [800, 850]
    assert [r["link.lmkd.kill_timeout_ms"] for r in kt_rows] == [1000, 1000]
    assert [r["blocked_steps"] for r in kt_rows] == [2, 2]
    nv_rows = [r for r in attr if r["reason"] == "no_victim"]
    assert [r["link.lmkd.min_adj"] for r in nv_rows] == [850, 850]
    assert [r["link.lmkd.kill_timeout_ms"] for r in nv_rows] == [0, 1000]
    assert [r["blocked_steps"] for r in nv_rows] == [3, 1]

    # 对账不变量：Σ 条目 steps == Σ 点 lmkd_blocked_steps == Σ 扁平两列；Σ 条目 points == 归属行数
    assert sum(e["steps"] for e in agg.values()) == sum(res.values("lmkd_blocked_steps")) == 8
    assert sum(e["steps"] for e in agg.values()) == sum(
        res.values("lmkd_blocked_reason_counts.kill_timeout")
    ) + sum(res.values("lmkd_blocked_reason_counts.no_victim"))
    assert sum(e["points"] for e in agg.values()) == len(attr) == 4
    assert sum(r["blocked_steps"] for r in attr) == 8

    # 副本隔离：改返回值不影响 points 与下一次调用
    snapshot_agg = res.blocked_reasons()
    snapshot_attr = res.blocked_reason_attribution()
    agg["kill_timeout"]["steps"] = 99
    agg["kill_timeout"]["share"] = 0.0
    attr.clear()
    assert res.blocked_reasons() == snapshot_agg
    assert res.blocked_reason_attribution() == snapshot_attr
    assert res.blocked_reasons() is not snapshot_agg
    assert res.blocked_reason_attribution() is not snapshot_attr
    assert res.points[1].lmkd_blocked_reason_counts == {"kill_timeout": 2}
    assert res.points[3].lmkd_blocked_reason_counts == {"kill_timeout": 2, "no_victim": 1}


# ---------------------------------------------------------------------------
# 走查 DS：share 四舍五入与子网格上的阻断视图
# ---------------------------------------------------------------------------


def test_blocked_reasons_whatif_min_adj_axis_and_subset():
    """走查 DS：`min_adj [750, 800, 850]` 网格的 share（6/7、1/7）与子网格（850 / 750）上的阻断视图。"""
    res = _cm_scan()
    assert res.axis_names == ("link.lmkd.min_adj",)
    assert len(res) == 3
    assert res.values("lmkd_blocked_steps") == [2, 2, 3]
    assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [2, 2, 2]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 1]

    agg = res.blocked_reasons()
    assert list(agg.keys()) == ["kill_timeout", "no_victim"]
    assert agg == {
        "kill_timeout": _reason_entry("kill_timeout", 6, 3, 2, 0.857143),
        "no_victim": _reason_entry("no_victim", 1, 1, 1, 0.142857),
    }
    assert round(agg["kill_timeout"]["share"] + agg["no_victim"]["share"], 6) == 1.0

    attr = res.blocked_reason_attribution()
    assert attr == [
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 750}),
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 800}),
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 850}),
        _whatif_blocked_row("no_victim", 1, **{"link.lmkd.min_adj": 850}),
    ]
    for row in attr:
        assert list(row.keys()) == ["link.lmkd.min_adj", *BLOCKED_REASON_ROW_KEYS]
    assert sum(r["blocked_steps"] for r in attr) == 7

    # 子网格：subset(min_adj=850) → kill_timeout 2/3、no_victim 1/3；归属 = 原归属后两行
    sub850 = res.subset({"link.lmkd.min_adj": 850})
    assert len(sub850) == 1
    assert sub850.blocked_reasons() == {
        "kill_timeout": _reason_entry("kill_timeout", 2, 1, 2, 0.666667),
        "no_victim": _reason_entry("no_victim", 1, 1, 1, 0.333333),
    }
    sub850_attr = sub850.blocked_reason_attribution()
    assert sub850_attr == [
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 850}),
        _whatif_blocked_row("no_victim", 1, **{"link.lmkd.min_adj": 850}),
    ]
    assert sub850.values("lmkd_blocked_steps") == [3]

    # 子网格：subset(min_adj=750)（关键字写法经 **{"link.lmkd.min_adj": 750}）→ 只有 kill_timeout、share 1.0
    sub750 = res.subset(**{"link.lmkd.min_adj": 750})
    assert sub750.blocked_reasons() == {
        "kill_timeout": _reason_entry("kill_timeout", 2, 1, 2, 1.0),
    }
    assert sub750.blocked_reason_attribution() == [
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 750}),
    ]
    # 原网格不变
    assert res.values("lmkd_blocked_steps") == [2, 2, 3]
    assert res.blocked_reasons() == agg


# ---------------------------------------------------------------------------
# 走查 DT：零阻断基线（CN 底座 heaviest 两档 + lmkd=None）
# ---------------------------------------------------------------------------


def test_blocked_reasons_zero_baseline():
    """走查 DT：CN 底座 `kill_heaviest [True, False]` 与 `lmkd=None` 的 what-if——没有任何阻断 → `{}` / `[]`。"""
    cn = _cn_scan()
    assert len(cn) == 2
    assert cn.killed_pids({"link.lmkd.kill_heaviest": True}) == (303,)
    assert cn.killed_pids({"link.lmkd.kill_heaviest": False}) == (301, 302, 303)
    assert cn.values("lmkd_blocked_steps") == [0, 0]
    assert cn.values("lmkd_blocked_reason_counts.kill_timeout") == [0, 0]
    assert cn.values("lmkd_blocked_reason_counts.no_victim") == [0, 0]
    assert cn.blocked_reasons() == {}
    assert cn.blocked_reason_attribution() == []
    for point in cn.points:
        assert point.lmkd_blocked_reason_counts == {}
    # 子网格同样空
    sub_heavy = cn.subset({"link.lmkd.kill_heaviest": True})
    assert len(sub_heavy) == 1
    assert sub_heavy.blocked_reasons() == {}
    assert sub_heavy.blocked_reason_attribution() == []

    # lmkd=None 的 what-if：link.low_kb [500] 单点，没有任何 LMKD 记录
    plain = _run({"link.low_kb": [500]}, link=GlobalLinkConfig(min_kb=200, low_kb=500))
    assert len(plain) == 1
    assert plain.points[0].lmkd_blocked_reason_counts == {}
    assert plain.values("lmkd_blocked_steps") == [0]
    assert plain.blocked_reasons() == {}
    assert plain.blocked_reason_attribution() == []
    assert plain.blocked_reasons() is not plain.blocked_reasons()
    assert plain.blocked_reason_attribution() is not plain.blocked_reason_attribution()


# ---------------------------------------------------------------------------
# 走查 DU：代价-收益报告的阻断原因分布 / 归属 / 子报告
# ---------------------------------------------------------------------------


def test_blocked_reasons_cost_benefit_report():
    """走查 DU：DI 3 行报告的阻断视图、与 `grid` 同名视图对照、子报告过滤、前沿 / 评分 / detail_rows 不变。"""
    report = _ct_report()
    rows = report.rows
    assert len(rows) == 3
    assert [r.lmkd_blocked_steps for r in rows] == [0, 2, 3]
    assert [r.lmkd_blocked_reason_counts for r in rows] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]

    agg = report.blocked_reasons()
    assert list(agg.keys()) == ["kill_timeout"]
    assert agg == {"kill_timeout": _reason_entry("kill_timeout", 5, 2, 3, 1.0)}
    assert list(agg["kill_timeout"].keys()) == list(BLOCKED_BY_REASON_KEYS)
    # 与网格层同名视图逐字段一致（但是不同对象）
    grid_agg = report.grid.blocked_reasons()
    assert agg == grid_agg
    assert agg is not grid_agg

    attr = report.blocked_reason_attribution()
    assert attr == [
        _report_blocked_row(1000, "kill_timeout", 2),
        _report_blocked_row(2000, "kill_timeout", 3),
    ]
    for row in attr:
        assert list(row.keys()) == [*_REPORT_PARAM_KEYS, *BLOCKED_REASON_ROW_KEYS]
    assert [r["lmkd_kill_timeout_ms"] for r in attr] == [1000, 2000]
    assert [r["blocked_steps"] for r in attr] == [2, 3]
    assert all(r["lmkd_min_adj"] == 800 and r["lmkd_kill_heaviest"] is True for r in attr)
    assert all(r["low_kb"] == 500 and r["protect_low"] is True for r in attr)

    # 与 grid.blocked_reason_attribution() 的 2 个归属键逐行一致（网格行参数是规范轴名 3 键）
    grid_attr = report.grid.blocked_reason_attribution()
    assert len(grid_attr) == len(attr) == 2
    assert grid_attr[0] == _whatif_blocked_row(
        "kill_timeout", 2, **{"link.low_kb": 500, "link.protect_low": True, "link.lmkd.kill_timeout_ms": 1000}
    )
    row_keys = list(BLOCKED_REASON_ROW_KEYS)
    assert [{k: r[k] for k in row_keys} for r in attr] == [
        {k: r[k] for k in row_keys} for r in grid_attr
    ]

    # 子报告：过滤到 0 冷却 → 空阻断；过滤到 1000 / 2000 → 单行归属
    sub0 = report.subset(lmkd_kill_timeout_ms=0)
    assert sub0.blocked_reasons() == {}
    assert sub0.blocked_reason_attribution() == []
    sub1000 = report.subset(lmkd_kill_timeout_ms=1000)
    assert sub1000.blocked_reasons() == {"kill_timeout": _reason_entry("kill_timeout", 2, 1, 2, 1.0)}
    assert sub1000.blocked_reason_attribution() == [_report_blocked_row(1000, "kill_timeout", 2)]
    sub2000 = report.subset(lmkd_kill_timeout_ms=2000)
    assert sub2000.blocked_reasons() == {"kill_timeout": _reason_entry("kill_timeout", 3, 1, 3, 1.0)}
    assert sub2000.blocked_reason_attribution() == [_report_blocked_row(2000, "kill_timeout", 3)]
    # 全保留子报告：视图逐字段等于全报告，但不是同一个对象
    same = report.subset(low_kb=500, protect_low=True)
    assert len(same) == 3
    assert same.blocked_reasons() == agg
    assert same.blocked_reasons() is not agg
    assert same.blocked_reason_attribution() == attr
    assert same.blocked_reason_attribution() is not attr

    # 既有口径零改动：默认前沿 / 评分顺序 / detail_rows 的阻断原因字典不变
    assert report.pareto() == [rows[0]]
    ranked = report.score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})
    assert [r.lmkd_kill_timeout_ms for r, _ in ranked] == [0, 2000, 1000]
    detail = report.detail_rows()
    assert [d["lmkd_blocked_reason_counts"] for d in detail] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]
    assert [d["lmkd_blocked_steps"] for d in detail] == [0, 2, 3]

    # 副本隔离：改返回值不影响 rows / grid 与下一次调用
    snapshot_attr = report.blocked_reason_attribution()
    agg["kill_timeout"]["steps"] = 99
    attr[0]["blocked_steps"] = 99
    attr[0]["reason"] = "bogus"
    assert report.blocked_reasons() == {"kill_timeout": _reason_entry("kill_timeout", 5, 2, 3, 1.0)}
    assert report.blocked_reason_attribution() == snapshot_attr
    assert rows[1].lmkd_blocked_reason_counts == {"kill_timeout": 2}
    assert report.grid.points[2].lmkd_blocked_reason_counts == {"kill_timeout": 3}


# ---------------------------------------------------------------------------
# 走查 DV：代价-收益 lmkd=None 基线报告的阻断视图
# ---------------------------------------------------------------------------


def test_blocked_reasons_cost_benefit_lmkd_none_baseline():
    """走查 DV：`lmkd=None` 基线报告（1 行）——阻断视图退化为 `{}` / `[]`，子报告同样可用。"""
    report = _plain_report()
    assert len(report) == 1
    assert report.rows[0].lmkd_blocked_reason_counts == {}
    assert report.rows[0].lmkd_blocked_steps == 0
    assert report.blocked_reasons() == {}
    assert report.blocked_reason_attribution() == []
    assert report.grid.blocked_reasons() == {}
    assert report.grid.blocked_reason_attribution() == []
    sub = report.subset(low_kb=500)
    assert len(sub) == 1
    assert sub.blocked_reasons() == {}
    assert sub.blocked_reason_attribution() == []
    assert sub.detail_rows()[0]["lmkd_blocked_reason_counts"] == {}
    assert report.detail_rows()[0]["lmkd_blocked_reason_counts"] == {}


# ---------------------------------------------------------------------------
# 走查 DW：模块级纯函数 aggregate_blocked_reasons
# ---------------------------------------------------------------------------


def test_aggregate_blocked_reasons_pure_function():
    """走查 DW：多原因 / 忽略 <= 0 / 首次出现顺序 / 生成器与 tuple 入参 / 空输入 / 副本隔离。"""
    raw = [
        {"kill_timeout": 2},
        {},
        {"no_victim": 3, "kill_timeout": 1, "unknown_reason": 1},
        {"kill_timeout": 0, "no_victim": -1},
    ]
    snapshot = [dict(d) for d in raw]
    agg = aggregate_blocked_reasons(raw)
    assert raw == snapshot  # 入参不被改写
    # 原因外层键序 = 首次出现的先后（p0 kill_timeout → p2 no_victim → p2 unknown_reason）；0 / 负数忽略
    assert list(agg.keys()) == ["kill_timeout", "no_victim", "unknown_reason"]
    expect = {
        "kill_timeout": _reason_entry("kill_timeout", 3, 2, 2, 0.428571),
        "no_victim": _reason_entry("no_victim", 3, 1, 3, 0.428571),
        "unknown_reason": _reason_entry("unknown_reason", 1, 1, 1, 0.142857),
    }
    assert agg == expect
    for entry in agg.values():
        assert list(entry.keys()) == list(BLOCKED_BY_REASON_KEYS)

    # 任意可迭代入参（generator / tuple / list）结果相同
    assert aggregate_blocked_reasons(iter(raw)) == expect
    assert aggregate_blocked_reasons(tuple(raw)) == expect
    assert aggregate_blocked_reasons(list(raw)) == expect

    # 空输入 / 全空映射 / 次数全 <= 0 → 没有任何阻断
    assert aggregate_blocked_reasons([]) == {}
    assert aggregate_blocked_reasons([{}, {}]) == {}
    assert aggregate_blocked_reasons(iter([])) == {}
    assert aggregate_blocked_reasons([{"kill_timeout": 0}, {"no_victim": -3}]) == {}

    # 单原因 → share 1.0
    assert aggregate_blocked_reasons([{"kill_timeout": 5}]) == {
        "kill_timeout": _reason_entry("kill_timeout", 5, 1, 5, 1.0),
    }

    # 同一映射内的键序决定外层首次出现顺序（不按原因名字典序、也不按 LMKD_BLOCKED_REASONS 固定顺序）
    flipped = aggregate_blocked_reasons([{"no_victim": 1, "kill_timeout": 2}])
    assert list(flipped.keys()) == ["no_victim", "kill_timeout"]
    assert flipped["no_victim"] == _reason_entry("no_victim", 1, 1, 1, 0.333333)
    assert flipped["kill_timeout"] == _reason_entry("kill_timeout", 2, 1, 2, 0.666667)

    # 副本隔离：改返回值不影响下一次调用
    agg["kill_timeout"]["steps"] = 99
    agg["kill_timeout"]["share"] = 0.0
    agg["no_victim"]["points"] = 0
    again = aggregate_blocked_reasons(raw)
    assert again == expect
    assert again is not agg
    assert raw == snapshot
