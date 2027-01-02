"""整机联动跨点视图的子网格过滤与按点归属（knowledge/04 第 4.19 节，7.34）。

覆盖：`memcg_global_whatif` 新增的模块级纯函数 `select_subgrid(points, axis_names, axis_values, criteria)`、
常量 `KILL_RECORD_KEYS`、`MemcgGlobalWhatIfResult.subset(criteria=None, **kwargs)` / `kill_attribution()`，以及
`memcg_global_cost_benefit` 报告的 `MemcgGlobalCostBenefitReport.subset(...)` / `kill_attribution()` 与常量
`REPORT_FIELD_AXES`：

- 走查 DL：what-if 网格 `link.lmkd.min_adj [800, 850] × link.lmkd.kill_timeout_ms [0, 1000]`（走查 CP / CU 网格）的
  `subset()`：轴取值收窄、点对象复用、子网格上查询方法（find / marginal / pivot / best / rows）照常可用、
  跨点视图（kills_by_pid / kill_timeline / kill_attribution）只统计子网格、链式过滤、原结果不变；
- 走查 DM：`subset()` / `select_subgrid()` 的校验与报错文案，以及 `find` 在子网格上的多匹配报错；
- 走查 DN：what-if `kill_attribution()`（走查 DF 2 点网格 3 行、走查 DH CN 底座 heaviest `[True, False]` 4 行、`lmkd=None` 空）；
- 走查 DO：代价-收益报告 `subset()`（走查 DI 3 行网格 → 过滤成 1 行 / 全保留 / 链式）：行、`grid`、轴元组属性同步收窄；
- 走查 DP：代价-收益报告 `subset()` 的校验报错（未扫轴 / 缺组 / 非法取值）与 `lmkd=None` 报告基线；
- 走查 DQ：代价-收益报告 `kill_attribution()`（走查 DI 5 行）与 `grid.kill_attribution()` 对照、副本隔离、按参数派生。

数值全部由 `memcg_global_whatif.py` / `memcg_global_cost_benefit.py` 的确定性规则手算（与 7.29 走查 CI / 7.30 走查 CP /
7.31 走查 CT ~ CU / 7.32 走查 CZ ~ DA / 7.33 走查 DF ~ DI 同底座），不依赖 pytest 以外任何库。
"""
import re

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
    REPORT_FIELD_AXES,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import (
    KILL_RECORD_KEYS,
    MemcgGlobalWhatIfResult,
    run_memcg_global_grid,
    select_subgrid,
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
    """走查 CP / CU 的 2×2 网格：min_adj [800, 850] × kill_timeout_ms [0, 1000]（点序 (800,0)(800,1000)(850,0)(850,1000)）。"""
    return _run({"link.lmkd.min_adj": [800, 850], "link.lmkd.kill_timeout_ms": [0, 1000]})


# ---------------------------------------------------------------------------
# CN 底座（7.30 走查 CN / 7.32 走查 CZ / 7.33 走查 DH）：三个 adj 900 的候选，体重 100 / 100 / 400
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


def _ct_scan():
    """走查 CT / DI / DC 的代价-收益报告：low (500,) × protect (True,) × lmkd kill_timeout_ms (0, 1000, 2000)。"""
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
    """走查 DJ 的 lmkd=None 基线报告：只有 low (500,) × protect (True,) 两轴 1 行。"""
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


def _pid_entry(pid, name, adj, kills, freed_total, ts_ms, group="app"):
    """与 `aggregate_kills_by_pid` 条目同键序（`KILLS_BY_PID_KEYS`）的期望字典。"""
    return {
        "pid": pid,
        "name": name,
        "group": group,
        "oom_score_adj": adj,
        "kills": kills,
        "freed_kb_total": freed_total,
        "ts_ms": ts_ms,
    }


def _tl_entry(ts_ms, kills, freed_total, pids, points):
    """与 `aggregate_kill_timeline` 每条同键序（`KILL_TIMELINE_KEYS`）的期望字典。"""
    return {
        "ts_ms": ts_ms,
        "kills": kills,
        "freed_kb_total": freed_total,
        "pids": pids,
        "points": points,
    }


def _ci_kill_row(ts_ms, pid, name, adj, freed_kb, **point_params):
    """what-if `kill_attribution()` 的期望行：点参数在前、`KILL_RECORD_KEYS` 7 键在后。"""
    row = dict(point_params)
    row.update(
        {
            "ts_ms": ts_ms,
            "group": "app",
            "pid": pid,
            "name": name,
            "oom_score_adj": adj,
            "freed_kb": freed_kb,
            "reason": "lmkd_under_min",
        }
    )
    return row


def _report_kill_row(timeout_ms, ts_ms, pid, name, adj, freed_kb):
    """代价-收益报告 `kill_attribution()` 的期望行（CI 底座 + 只扫 lmkd_kill_timeout_ms 的 3 行网格）。"""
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
        "lmkd_kill_timeout_ms": timeout_ms,
        "lmkd_kill_heaviest": True,
    }
    row.update(
        {
            "ts_ms": ts_ms,
            "group": "app",
            "pid": pid,
            "name": name,
            "oom_score_adj": adj,
            "freed_kb": freed_kb,
            "reason": "lmkd_under_min",
        }
    )
    return row


# ---------------------------------------------------------------------------
# 走查 DL：what-if 网格 subset()——轴收窄 / 点复用 / 子网格查询 / 跨点视图 / 链式 / 原结果不变
# ---------------------------------------------------------------------------


def test_subset_whatif_narrows_axes_and_keeps_queries():
    """走查 DL：CP 2×2 网格按 min_adj=800 过滤 → 2 点、axis_values 收窄、查询与跨点视图只算子网格。"""
    res = _cp_scan()
    assert res.axis_names == ("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms")
    assert res.axis_values == {
        "link.lmkd.min_adj": (800, 850),
        "link.lmkd.kill_timeout_ms": (0, 1000),
    }
    assert len(res) == 4
    # 走查 CP 的标量（过滤前）：kills [2, 2, 1, 1]、blocked [0, 2, 3, 3]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]

    # ---- 过滤 min_adj=800：留点序 (800,0)(800,1000) ----
    sub = res.subset({"link.lmkd.min_adj": 800})
    assert isinstance(sub, MemcgGlobalWhatIfResult)
    assert sub is not res
    assert sub.axis_names == res.axis_names
    assert sub.axis_values == {
        "link.lmkd.min_adj": (800,),
        "link.lmkd.kill_timeout_ms": (0, 1000),
    }
    assert len(sub) == 2
    assert [p.params for p in sub.points] == [
        {"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 0},
        {"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000},
    ]
    # 点对象不可变、直接复用
    assert sub.points[0] is res.points[0]
    assert sub.points[1] is res.points[1]
    assert sub.values("lmkd_kills") == [2, 2]
    assert sub.values("lmkd_blocked_steps") == [0, 2]

    # ---- 子网格上的跨点视图只统计子网格里的 2 个点 ----
    # (800,0)：101@0 + 102@0；(800,1000)：101@0 + 102@1000
    by_pid = sub.kills_by_pid()
    assert list(by_pid) == [101, 102]
    assert by_pid[101] == _pid_entry(101, "v1", 900, 2, 200, (0, 0))
    assert by_pid[102] == _pid_entry(102, "v2", 800, 2, 200, (0, 1000))
    assert sub.kill_timeline() == [
        _tl_entry(0, 3, 300, (101, 102), 2),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    assert sub.kill_attribution() == [
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 0}),
        _ci_kill_row(0, 102, "v2", 800, 100, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 0}),
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000}),
        _ci_kill_row(1000, 102, "v2", 800, 100, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000}),
    ]

    # ---- 子网格上 whatif_query 层照常可用 ----
    assert sub.find({"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000}) is res.points[1]
    assert sub.find({"link.lmkd.kill_timeout_ms": 0}) is res.points[0]
    assert sub.marginal("link.lmkd.min_adj", "lmkd_kills") == {800: 2.0}
    assert sub.marginal("link.lmkd.kill_timeout_ms", "lmkd_kills") == {0: 2.0, 1000: 2.0}
    assert sub.pivot("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms", "lmkd_kills") == {
        (800, 0): 2.0,
        (800, 1000): 2.0,
    }
    assert sub.best("lmkd_blocked_steps", minimize=True) is res.points[0]
    assert sub.best("lmkd_blocked_steps", minimize=False) is res.points[1]
    assert sub.rows(["lmkd_kills"]) == [
        {"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 0, "lmkd_kills": 2},
        {"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000, "lmkd_kills": 2},
    ]

    # ---- 关键字参数形式过滤成单点：min_adj=850 × kill_timeout_ms=1000 → (850,1000) 只杀 101@0 ----
    one = res.subset(**{"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000})
    assert one.axis_values == {
        "link.lmkd.min_adj": (850,),
        "link.lmkd.kill_timeout_ms": (1000,),
    }
    assert len(one) == 1
    assert one.points[0] is res.points[3]
    assert one.values("lmkd_kills") == [1]
    assert one.kills_by_pid() == {101: _pid_entry(101, "v1", 900, 1, 100, (0,))}
    assert one.kill_timeline() == [_tl_entry(0, 1, 100, (101,), 1)]

    # ---- 映射 + 关键字混合过滤：(800,1000) 只杀 101@0 + 102@1000 ----
    mixed = res.subset({"link.lmkd.min_adj": 800}, **{"link.lmkd.kill_timeout_ms": 1000})
    assert len(mixed) == 1
    assert mixed.points[0] is res.points[1]
    assert mixed.kills_by_pid() == {
        101: _pid_entry(101, "v1", 900, 1, 100, (0,)),
        102: _pid_entry(102, "v2", 800, 1, 100, (1000,)),
    }
    assert mixed.kill_timeline() == [
        _tl_entry(0, 1, 100, (101,), 1),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]

    # ---- 链式过滤：先 min_adj=800 再 kill_timeout_ms=0 → (800,0) 一步连杀 101@0 + 102@0 ----
    chained = sub.subset({"link.lmkd.kill_timeout_ms": 0})
    assert chained.axis_values == {
        "link.lmkd.min_adj": (800,),
        "link.lmkd.kill_timeout_ms": (0,),
    }
    assert len(chained) == 1
    assert chained.points[0] is res.points[0]
    assert chained.kills_by_pid() == {
        101: _pid_entry(101, "v1", 900, 1, 100, (0,)),
        102: _pid_entry(102, "v2", 800, 1, 100, (0,)),
    }
    assert chained.kill_timeline() == [_tl_entry(0, 2, 200, (101, 102), 1)]

    # ---- 原结果不变：子网格不改 res 的 points / axis_values / 标量 / 跨点视图 ----
    assert len(res) == 4
    assert res.axis_values == {
        "link.lmkd.min_adj": (800, 850),
        "link.lmkd.kill_timeout_ms": (0, 1000),
    }
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    full = res.kills_by_pid()
    assert full[101] == _pid_entry(101, "v1", 900, 4, 400, (0, 0, 0, 0))
    assert full[102] == _pid_entry(102, "v2", 800, 2, 200, (0, 1000))
    assert res.kill_timeline() == [
        _tl_entry(0, 5, 500, (101, 102), 4),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]


# ---------------------------------------------------------------------------
# 走查 DM：subset() / select_subgrid() 的校验与报错，find 在子网格上的多匹配
# ---------------------------------------------------------------------------


def test_subset_whatif_validation_errors():
    """走查 DM：空条件 / 未知轴 / 无法解析轴 / 非法取值 / 空点集过滤的 ValueError 文案；子网格 find 多匹配。"""
    res = _cp_scan()

    with pytest.raises(ValueError, match=re.escape("subset 至少需要一个轴条件")):
        res.subset()
    with pytest.raises(ValueError, match=re.escape("subset 至少需要一个轴条件")):
        res.subset({})

    # 轴名格式合法但不属于本网格
    with pytest.raises(
        ValueError,
        match=re.escape(
            "未知轴 'link.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）"
        ),
    ):
        res.subset({"link.low_kb": 500})

    # 轴名无法解析（缺 link. / group. 前缀）
    with pytest.raises(ValueError, match=re.escape("无法识别的轴名 'low_kb'")):
        res.subset({"low_kb": 500})

    # 取值不在该轴的取值序列里
    with pytest.raises(
        ValueError,
        match=re.escape(
            "轴 'link.lmkd.min_adj' 的取值 999 不在本网格里（可选: [800, 850]）"
        ),
    ):
        res.subset({"link.lmkd.min_adj": 999})
    with pytest.raises(
        ValueError,
        match=re.escape(
            "轴 'link.lmkd.kill_timeout_ms' 的取值 500 不在本网格里（可选: [0, 1000]）"
        ),
    ):
        res.subset({"link.lmkd.kill_timeout_ms": 500})

    # 纯函数：点序列为空 → 过滤后没有任何点
    with pytest.raises(
        ValueError,
        match=re.escape("按条件 {link.lmkd.min_adj=800} 过滤后没有任何点"),
    ):
        select_subgrid(
            (),
            ("link.lmkd.min_adj",),
            {"link.lmkd.min_adj": (800,)},
            {"link.lmkd.min_adj": 800},
        )
    with pytest.raises(ValueError, match=re.escape("subset 至少需要一个轴条件")):
        select_subgrid((), ("link.lmkd.min_adj",), {"link.lmkd.min_adj": (800,)}, {})

    # 纯函数正常路径：单点过滤后 axis_values 收窄
    kept, narrowed = select_subgrid(
        res.points,
        res.axis_names,
        res.axis_values,
        {"link.lmkd.kill_timeout_ms": 0},
    )
    assert [p is res.points[i] for i, p in zip((0, 2), kept)] == [True, True]
    assert len(kept) == 2
    assert narrowed == {
        "link.lmkd.min_adj": (800, 850),
        "link.lmkd.kill_timeout_ms": (0,),
    }

    # 子网格上 find 只给了被过滤的轴 → 2 点匹配 → ValueError 提示补全其余轴
    sub = res.subset({"link.lmkd.min_adj": 800})
    with pytest.raises(
        ValueError,
        match=re.escape("匹配到 2 个点，请补全其余轴: link.lmkd.kill_timeout_ms"),
    ):
        sub.find({"link.lmkd.min_adj": 800})


# ---------------------------------------------------------------------------
# 走查 DN：what-if kill_attribution()——逐条击杀的按点归属明细
# ---------------------------------------------------------------------------


def test_kill_attribution_whatif_rows_and_isolation():
    """走查 DN：DF 2 点网格 3 行 / CN 底座 4 行 / lmkd=None 空；键序 = 点参数 → KILL_RECORD_KEYS；副本隔离。"""
    assert KILL_RECORD_KEYS == (
        "ts_ms",
        "group",
        "pid",
        "name",
        "oom_score_adj",
        "freed_kb",
        "reason",
    )

    # ---- 走查 DF：min_adj [800, 850] → 800 点 101@0 + 102@1000；850 点 101@0 ----
    res = _run({"link.lmkd.min_adj": [800, 850]})
    assert res.axis_names == ("link.lmkd.min_adj",)
    expected = [
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 800}),
        _ci_kill_row(1000, 102, "v2", 800, 100, **{"link.lmkd.min_adj": 800}),
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 850}),
    ]
    rows = res.kill_attribution()
    assert rows == expected
    # 行序 = 点序 + 点内击杀序；每行键序 = 点参数 → 7 个击杀键
    assert [row["link.lmkd.min_adj"] for row in rows] == [800, 800, 850]
    assert [row["pid"] for row in rows] == [101, 102, 101]
    assert [row["ts_ms"] for row in rows] == [0, 1000, 0]
    for row in rows:
        assert list(row.keys()) == ["link.lmkd.min_adj", *KILL_RECORD_KEYS]
        assert row["reason"] == "lmkd_under_min"
        assert row["group"] == "app"
        assert row["freed_kb"] == 100
    # 按点归属派生：101 是在 800 与 850 两个点被杀 → 正是 7.33 kills_by_pid 没记下的「哪些点」
    assert [r["link.lmkd.min_adj"] for r in rows if r["pid"] == 101] == [800, 850]
    # ts 0 上的 2 刀分别来自 800 点与 850 点 → 正是 7.33 kill_timeline 去重后丢掉的「哪个点杀的」
    assert [(r["link.lmkd.min_adj"], r["pid"]) for r in rows if r["ts_ms"] == 0] == [
        (800, 101),
        (850, 101),
    ]
    # 对账：行数 == Σ 点 lmkd_kills == Σ kills_by_pid[*].kills
    assert len(rows) == sum(res.values("lmkd_kills")) == 3
    assert sum(r["freed_kb"] for r in rows) == 300

    # 副本隔离：改返回行 / 清空列表后重算仍等于快照，points 的点级明细不变
    snapshot = [dict(row) for row in rows]
    rows[0]["freed_kb"] = 0
    rows[0]["pid"] = -1
    rows.pop()
    rows.clear()
    assert res.kill_attribution() == snapshot
    assert res.kill_attribution() is not res.kill_attribution()
    assert res.points[0].lmkd_killed_pids == (101, 102)
    assert len(res.points[0].lmkd_kill_records) == 2
    assert len(res.points[1].lmkd_kill_records) == 1

    # 子网格上的归属明细只含子网格的点
    sub_rows = res.subset({"link.lmkd.min_adj": 850}).kill_attribution()
    assert sub_rows == [expected[2]]

    # ---- 走查 DH 的 CN 底座 heaviest [True, False]：True 点 303@0；False 点 301@0 → 302@0 → 303@0 ----
    cn = _cn_scan()
    cn_rows = cn.kill_attribution()
    assert [row["pid"] for row in cn_rows] == [303, 301, 302, 303]
    assert [row["name"] for row in cn_rows] == ["h", "l1", "l2", "h"]
    assert [row["freed_kb"] for row in cn_rows] == [400, 100, 100, 400]
    assert [row["ts_ms"] for row in cn_rows] == [0, 0, 0, 0]
    assert [row["link.lmkd.kill_heaviest"] for row in cn_rows] == [True, False, False, False]
    # 303 在两个点都被杀（True 点 1 刀 + False 点 1 刀）
    assert [row["link.lmkd.kill_heaviest"] for row in cn_rows if row["pid"] == 303] == [True, False]
    assert sum(row["freed_kb"] for row in cn_rows) == 1000

    # ---- lmkd=None 零值基线：没有任何击杀 → [] ----
    plain = _run({"link.low_kb": [500]}, link=GlobalLinkConfig(min_kb=200, low_kb=500))
    assert plain.kill_attribution() == []
    assert plain.subset({"link.low_kb": 500}).kill_attribution() == []


# ---------------------------------------------------------------------------
# 走查 DO：代价-收益报告 subset()——行 / grid / 轴元组属性同步收窄
# ---------------------------------------------------------------------------


def test_cost_benefit_report_subset_narrows_rows_and_grid():
    """走查 DO：DI 3 行报告按 lmkd_kill_timeout_ms=1000 过滤成 1 行；全保留过滤不改值；链式过滤；原报告不变。"""
    report = _ct_scan()
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.kill_timeout_ms",
    )
    assert len(report.rows) == 3
    assert [r.lmkd_kills for r in report.rows] == [2, 2, 1]
    assert report.low_kb == (500,)
    assert report.protect_low == (True,)
    assert report.lmkd_min_adj == ()  # 快照字段不是本次扫描轴 → 轴元组恒空
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert report.lmkd_kill_heaviest == ()

    # ---- 过滤成 1 行：lmkd_kill_timeout_ms=1000（第 2 行：101@0 + 102@1000）----
    sub = report.subset(lmkd_kill_timeout_ms=1000)
    assert type(sub) is type(report)
    assert sub is not report
    assert len(sub) == 1
    assert sub.rows[0] is report.rows[1]  # 行对象不可变，直接复用
    assert sub.rows[0].lmkd_kill_timeout_ms == 1000
    assert sub.rows[0].lmkd_kills == 2

    # 轴元组属性同步收窄：被过滤轴只剩 1 个取值；未扫的轴仍空元组；compressibility_group 不变
    assert sub.low_kb == (500,)
    assert sub.protect_low == (True,)
    assert sub.compress_ms_per_mb == ()
    assert sub.swap_cost_some_per_mb == ()
    assert sub.zram_compress_ms_per_mb == ()
    assert sub.zram_compress_incompressible_ms_per_mb == ()
    assert sub.zram_compress_some_per_compress_ms == ()
    assert sub.compressibility_group is None
    assert sub.group_compressibility == ()
    assert sub.lmkd_min_adj == ()  # 未扫过的快照轴保持原空元组
    assert sub.lmkd_kill_timeout_ms == (1000,)
    assert sub.lmkd_kill_heaviest == ()

    # grid 与报告同步收窄
    assert sub.axis_names == report.axis_names
    assert sub.grid.axis_names == report.axis_names
    assert sub.grid.axis_values == {
        "link.low_kb": (500,),
        "link.protect_low": (True,),
        "link.lmkd.kill_timeout_ms": (1000,),
    }
    assert len(sub.grid.points) == 1
    assert sub.grid.points[0] is report.grid.points[1]

    # 跨点视图 / 归属明细落在子报告上
    assert sub.kills_by_pid() == {
        101: _pid_entry(101, "v1", 900, 1, 100, (0,)),
        102: _pid_entry(102, "v2", 800, 1, 100, (1000,)),
    }
    assert sub.kill_timeline() == [
        _tl_entry(0, 1, 100, (101,), 1),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    assert sub.kill_attribution() == [
        _report_kill_row(1000, 0, 101, "v1", 900, 100),
        _report_kill_row(1000, 1000, 102, "v2", 800, 100),
    ]
    for row in sub.kill_attribution():
        assert list(row.keys()) == [*_REPORT_PARAM_KEYS, *KILL_RECORD_KEYS]

    # 子报告上 find / pareto / score / detail_rows 照常可用
    assert sub.find(500, True, lmkd_kill_timeout_ms=1000) is report.rows[1]
    assert sub.pareto() == [sub.rows[0]]
    assert sub.score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0}) == [(sub.rows[0], 0.0)]
    detail = sub.detail_rows()
    assert len(detail) == 1
    assert detail[0]["lmkd_kill_timeout_ms"] == 1000
    assert detail[0]["lmkd_kills"] == 2
    assert len(detail[0]["lmkd_kill_records"]) == 2

    # ---- 全保留过滤：low_kb=500, protect_low=True → 3 行不变，视图同全报告 ----
    same = report.subset(low_kb=500, protect_low=True)
    assert same is not report
    assert len(same) == 3
    assert same.rows == report.rows
    assert all(same.rows[i] is report.rows[i] for i in range(3))
    assert same.grid.axis_values == {
        "link.low_kb": (500,),
        "link.protect_low": (True,),
        "link.lmkd.kill_timeout_ms": (0, 1000, 2000),
    }
    assert same.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert same.kills_by_pid() == report.kills_by_pid()
    assert same.kill_timeline() == report.kill_timeline()
    assert same.kill_attribution() == report.kill_attribution()

    # ---- 链式过滤：先 timeout=0 再 low_kb=500 → 第 1 行（一步连杀 101@0 + 102@0）----
    chained = report.subset(lmkd_kill_timeout_ms=0).subset(low_kb=500)
    assert len(chained) == 1
    assert chained.rows[0] is report.rows[0]
    assert chained.low_kb == (500,)
    assert chained.protect_low == (True,)
    assert chained.lmkd_min_adj == ()
    assert chained.lmkd_kill_timeout_ms == (0,)
    assert chained.lmkd_kill_heaviest == ()
    assert chained.grid.axis_values == {
        "link.low_kb": (500,),
        "link.protect_low": (True,),
        "link.lmkd.kill_timeout_ms": (0,),
    }
    assert chained.kills_by_pid() == {
        101: _pid_entry(101, "v1", 900, 1, 100, (0,)),
        102: _pid_entry(102, "v2", 800, 1, 100, (0,)),
    }
    assert chained.kill_timeline() == [_tl_entry(0, 2, 200, (101, 102), 1)]

    # ---- 原报告不变 ----
    assert len(report.rows) == 3
    assert report.grid.axis_values == {
        "link.low_kb": (500,),
        "link.protect_low": (True,),
        "link.lmkd.kill_timeout_ms": (0, 1000, 2000),
    }
    assert report.kills_by_pid() == {
        101: _pid_entry(101, "v1", 900, 3, 300, (0, 0, 0)),
        102: _pid_entry(102, "v2", 800, 2, 200, (0, 1000)),
    }
    assert report.rows[1].lmkd_kills == 2

    # REPORT_FIELD_AXES 映射表（10 条整机轴；group_compressibility 不在表里）
    assert REPORT_FIELD_AXES == {
        "low_kb": "link.low_kb",
        "protect_low": "link.protect_low",
        "compress_ms_per_mb": "link.compress_ms_per_mb",
        "swap_cost_some_per_mb": "link.swap_cost_some_per_mb",
        "zram_compress_ms_per_mb": "link.zram_compress.compress_ms_per_mb",
        "zram_compress_incompressible_ms_per_mb": "link.zram_compress.incompressible_ms_per_mb",
        "zram_compress_some_per_compress_ms": "link.zram_compress.some_per_compress_ms",
        "lmkd_min_adj": "link.lmkd.min_adj",
        "lmkd_kill_timeout_ms": "link.lmkd.kill_timeout_ms",
        "lmkd_kill_heaviest": "link.lmkd.kill_heaviest",
    }


# ---------------------------------------------------------------------------
# 走查 DP：代价-收益报告 subset() 的校验报错 + lmkd=None 报告基线
# ---------------------------------------------------------------------------


def test_cost_benefit_report_subset_validation_and_plain_baseline():
    """走查 DP：空条件 / 未扫轴 / 缺组 / 非法取值；lmkd=None 报告上的 subset 与空视图。"""
    report = _ct_scan()

    with pytest.raises(ValueError, match=re.escape("subset 至少需要一个轴条件")):
        report.subset()

    # 本次没扫的轴（compress 轴 / lmkd 以外的轴）
    with pytest.raises(
        ValueError,
        match=re.escape(
            "本次扫描没有扫轴 'link.zram_compress.compress_ms_per_mb'"
            "（已扫轴: link.low_kb, link.protect_low, link.lmkd.kill_timeout_ms）"
        ),
    ):
        report.subset(zram_compress_ms_per_mb=5.0)
    # 没指定 compressibility_group 却按组可压缩性过滤
    with pytest.raises(
        ValueError,
        match=re.escape(
            "group_compressibility 过滤需要本次扫描指定了 compressibility_group"
        ),
    ):
        report.subset(group_compressibility=0.5)

    # 取值不在该轴取值序列里（委托 grid.subset，文案与 select_subgrid 一致）
    with pytest.raises(
        ValueError,
        match=re.escape(
            "轴 'link.lmkd.kill_timeout_ms' 的取值 1500 不在本网格里（可选: [0, 1000, 2000]）"
        ),
    ):
        report.subset(lmkd_kill_timeout_ms=1500)
    with pytest.raises(
        ValueError,
        match=re.escape("轴 'link.low_kb' 的取值 600 不在本网格里（可选: [500]）"),
    ):
        report.subset(low_kb=600)

    # 错值与另一个合法条件混用 → 先在映射阶段就报「没扫轴」，不会静默忽略
    with pytest.raises(
        ValueError, match=re.escape("本次扫描没有扫轴 'link.compress_ms_per_mb'")
    ):
        report.subset(compress_ms_per_mb=0.0)

    # ---- lmkd=None 报告基线：两轴 1 行，lmkd 相关轴都没扫 ----
    plain = _plain_report()
    assert plain.axis_names == ("link.low_kb", "link.protect_low")
    assert plain.lmkd_min_adj == ()
    assert plain.lmkd_kill_timeout_ms == ()
    assert plain.lmkd_kill_heaviest == ()
    assert plain.rows[0].lmkd_kill_records == ()

    with pytest.raises(
        ValueError,
        match=re.escape(
            "本次扫描没有扫轴 'link.lmkd.min_adj'（已扫轴: link.low_kb, link.protect_low）"
        ),
    ):
        plain.subset(lmkd_min_adj=800)

    plain_sub = plain.subset(low_kb=500)
    assert len(plain_sub) == 1
    assert plain_sub.rows[0] is plain.rows[0]
    assert plain_sub.low_kb == (500,)
    assert plain_sub.protect_low == (True,)
    assert plain_sub.grid.axis_values == {
        "link.low_kb": (500,),
        "link.protect_low": (True,),
    }
    assert plain_sub.lmkd_min_adj == ()
    assert plain_sub.lmkd_kill_timeout_ms == ()
    assert plain_sub.lmkd_kill_heaviest == ()
    assert plain_sub.kills_by_pid() == {}
    assert plain_sub.kill_timeline() == []
    assert plain_sub.kill_attribution() == []
    assert plain_sub.find(500, True) is plain.rows[0]
    assert plain_sub.detail_rows()[0]["lmkd_kill_records"] == []
    assert plain_sub.detail_rows()[0]["lmkd_kills"] == 0


# ---------------------------------------------------------------------------
# 走查 DQ：代价-收益报告 kill_attribution()——与 grid 对照、按参数派生、副本隔离
# ---------------------------------------------------------------------------


def test_cost_benefit_report_kill_attribution_matches_grid():
    """走查 DQ：DI 3 行报告 5 条击杀归属行；与 grid.kill_attribution() 击杀键逐字段一致；副本隔离。"""
    report = _ct_scan()
    rows = report.kill_attribution()
    expected = [
        _report_kill_row(0, 0, 101, "v1", 900, 100),
        _report_kill_row(0, 0, 102, "v2", 800, 100),
        _report_kill_row(1000, 0, 101, "v1", 900, 100),
        _report_kill_row(1000, 1000, 102, "v2", 800, 100),
        _report_kill_row(2000, 0, 101, "v1", 900, 100),
    ]
    assert rows == expected
    assert len(rows) == sum(r.lmkd_kills for r in report.rows) == sum(
        len(r.lmkd_kill_records) for r in report.rows
    ) == 5
    assert [row["lmkd_kill_timeout_ms"] for row in rows] == [0, 0, 1000, 1000, 2000]
    assert [row["pid"] for row in rows] == [101, 102, 101, 102, 101]
    assert [row["ts_ms"] for row in rows] == [0, 0, 0, 1000, 0]
    for row in rows:
        assert list(row.keys()) == [*_REPORT_PARAM_KEYS, *KILL_RECORD_KEYS]
        assert row["reason"] == "lmkd_under_min"
        assert row["low_kb"] == 500
        assert row["protect_low"] is True
        assert row["lmkd_min_adj"] == 800
        assert row["lmkd_kill_heaviest"] is True
        assert row["freed_kb"] == 100

    # 按 pid 派生「在哪些参数组合被杀」：101 在三档冷却都杀过，102 只在 0 / 1000 杀过
    assert [r["lmkd_kill_timeout_ms"] for r in rows if r["pid"] == 101] == [0, 1000, 2000]
    assert [r["lmkd_kill_timeout_ms"] for r in rows if r["pid"] == 102] == [0, 1000]
    # 按 ts 派生「这一刀哪个点杀的」：ts 0 上 4 刀——timeout 0 行同步连杀 101 → 102（2 刀），
    # timeout 1000 行与 timeout 2000 行各杀 101（1 刀）→ (0, 101) / (0, 102) / (1000, 101) / (2000, 101)
    assert [(r["lmkd_kill_timeout_ms"], r["pid"]) for r in rows if r["ts_ms"] == 0] == [
        (0, 101),
        (0, 102),
        (1000, 101),
        (2000, 101),
    ]

    # 与 grid.kill_attribution()（点参数 → 7 个击杀键）逐行对照：行数一致、7 个击杀键逐字段一致
    grid_rows = report.grid.kill_attribution()
    assert len(grid_rows) == len(rows) == 5
    kill_keys = list(KILL_RECORD_KEYS)
    assert [{k: row[k] for k in kill_keys} for row in rows] == [
        {k: row[k] for k in kill_keys} for row in grid_rows
    ]
    # 点参数不同：报告行是 11 个行参数快照，grid 行是 3 个规范轴名
    assert list(grid_rows[0].keys()) == [
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.kill_timeout_ms",
        *KILL_RECORD_KEYS,
    ]
    assert grid_rows[0]["link.lmkd.kill_timeout_ms"] == 0
    assert grid_rows[2]["link.lmkd.kill_timeout_ms"] == 1000
    assert grid_rows[4]["link.lmkd.kill_timeout_ms"] == 2000

    # 子报告按行过滤
    sub_rows = report.subset(lmkd_kill_timeout_ms=0).kill_attribution()
    assert sub_rows == expected[:2]
    assert report.subset(lmkd_kill_timeout_ms=2000).kill_attribution() == [expected[4]]

    # 副本隔离：改返回行 / 清空 list 后重算 == 快照；rows[*].lmkd_kill_records 与 grid 不受影响
    snapshot = [dict(row) for row in rows]
    rows[0]["lmkd_kill_timeout_ms"] = -1
    rows[0]["freed_kb"] = 0
    rows.pop()
    rows.clear()
    assert report.kill_attribution() == snapshot
    assert report.rows[0].lmkd_kills == 2
    assert len(report.rows[0].lmkd_kill_records) == 2
    assert len(report.grid.points[0].lmkd_kill_records) == 2
    assert report.grid.kill_attribution()[0]["freed_kb"] == 100

    # lmkd=None 报告：空
    assert _plain_report().kill_attribution() == []
