"""整机联动 LMKD 击杀明细下沉到点级 / 行级输出（knowledge/04 第 4.17 节，7.32）。

覆盖：`memcg_global_whatif` 的 `MemcgGlobalWhatIfPoint` 末尾 3 个明细字段（`lmkd_killed_pids` /
`lmkd_blocked_reason_counts` / `lmkd_kill_records`，非标量、不进 `summary` / `pareto` / `score`）、
`LMKD_DETAIL_KEYS`、`kill_record_dict`（键序 `ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`）、
`MemcgGlobalWhatIfResult` 的 4 个查询方法（`killed_pids / blocked_reason_counts / kill_records / detail_rows`，
都委托 `find(params)`）、`memcg_global_cost_benefit` 的 `MemcgGlobalCostBenefitRow` 末尾 3 个同名明细字段与
`MemcgGlobalCostBenefitReport.detail_rows()`：

- 走查 CY：CI 底座 `link.lmkd.min_adj [800, 850]` 的点级明细与访问器（副本隔离、summary 仍只有标量键）；
- 走查 CZ：CN 底座 `link.lmkd.kill_heaviest [True, False]` 的击杀记录逐字段与 `kill_record_dict` 键序；
- 走查 DA：CI 底座 `link.lmkd.kill_timeout_ms [0, 1000, 2000]` 的击杀记录时间戳（0 冷却同步连杀都在 ts 0）；
- 走查 DB：`detail_rows()` 的行键 / 行序 / 与 `rows(metrics)` 互补 / 返回值副本隔离；
- 走查 DC：代价-收益扫描 `lmkd_kill_timeout_ms` 3 行的行级明细 + `report.detail_rows()` 16 键 + 前沿 / 评分不变；
- 走查 DD：`link.lmkd=None` 零值基线（代价-收益侧与 what-if 侧）与旧位置参数 / 默认值向后兼容；
- 走查 DE：明细字段不能当标量指标、访问器的 `find` 报错路径（部分匹配 / 未知轴 / 无匹配）、基准 lmkd=None 守卫。

数值全部由 `memcg.py` + `memcg_global.py` + `memcg_global_whatif.py` + `memcg_global_cost_benefit.py`
的确定性规则手算（与 7.29 走查 CI / 7.30 走查 CM ~ CP / 7.31 走查 CT ~ CU 同底座），不依赖 pytest 以外任何库。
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
)
from sysperf.memcg_global_cost_benefit import (
    MemcgGlobalCostBenefitRow,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import (
    LMKD_DETAIL_KEYS,
    MemcgGlobalWhatIfPoint,
    kill_record_dict,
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


def _kill(ts_ms, pid, name, adj, freed_kb):
    """CI / CN 底座上的 `GlobalLinkKill` 速记（组恒 app、reason 恒 lmkd_under_min）。"""
    return GlobalLinkKill(
        ts_ms=ts_ms,
        group="app",
        pid=pid,
        name=name,
        oom_score_adj=adj,
        freed_kb=freed_kb,
        reason=LMKD_UNDER_MIN_REASON,
    )


def _kill_dict(ts_ms, pid, name, adj, freed_kb):
    """与 `kill_record_dict` 同键序的期望字典。"""
    return {
        "ts_ms": ts_ms,
        "group": "app",
        "pid": pid,
        "name": name,
        "oom_score_adj": adj,
        "freed_kb": freed_kb,
        "reason": "lmkd_under_min",
    }


DETAIL_ROW_KEYS = [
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
    "lmkd_kills",
    "lmkd_blocked_steps",
    "lmkd_killed_pids",
    "lmkd_blocked_reason_counts",
    "lmkd_kill_records",
]


# ---------------------------------------------------------------------------
# 走查 CY：点级明细字段与查询访问器（CI 底座 link.lmkd.min_adj [800, 850]）
# ---------------------------------------------------------------------------


def test_lmkd_detail_point_fields_and_accessors():
    """走查 CY：点级 3 个明细字段（pid 元组 / 原因原字典 / GlobalLinkKill 记录）+ 4 个访问器；summary 仍只有标量键。"""
    assert LMKD_DETAIL_KEYS == (
        "lmkd_killed_pids",
        "lmkd_blocked_reason_counts",
        "lmkd_kill_records",
    )

    res = _run({"link.lmkd.min_adj": [800, 850]})
    assert res.axis_names == ("link.lmkd.min_adj",)
    assert len(res) == 2
    p800, p850 = res.points
    assert p800.params == {"link.lmkd.min_adj": 800}
    assert p850.params == {"link.lmkd.min_adj": 850}

    # 800（= 7.29 走查 CI）：步 1 杀 v1(101) → 冷却挡两步 → 步 3（ts 1000）杀 v2(102)；只记过 kill_timeout
    assert p800.lmkd_killed_pids == (101, 102)
    assert p800.lmkd_blocked_reason_counts == {"kill_timeout": 2}
    assert p800.lmkd_kill_records == (
        _kill(0, 101, "v1", 900, 100),
        _kill(1000, 102, "v2", 800, 100),
    )
    # 850：只杀 v1（v2 adj 800 永不够格 → 步 3 冷却解除后记 no_victim），原字典两个原因都在、不补 0
    assert p850.lmkd_killed_pids == (101,)
    assert p850.lmkd_blocked_reason_counts == {"kill_timeout": 2, "no_victim": 1}
    assert p850.lmkd_kill_records == (_kill(0, 101, "v1", 900, 100),)

    # 扁平化 summary 不变：仍只有标量键 + 固定两列（原字典 / pid 列表 / 记录都不进 summary）
    assert p800.summary["lmkd_kills"] == 2
    assert p850.summary["lmkd_kills"] == 1
    assert p850.summary["lmkd_blocked_steps"] == 3
    assert p850.summary["lmkd_blocked_reason_counts.kill_timeout"] == 2
    assert p850.summary["lmkd_blocked_reason_counts.no_victim"] == 1
    for key in LMKD_DETAIL_KEYS:
        assert key not in p800.summary
        assert key not in p850.summary
    # 与 7.30 走查 CM 的标量口径一致
    assert res.values("lmkd_kills") == [2, 1]
    assert res.values("lmkd_blocked_steps") == [2, 3]

    # 查询访问器：都委托 find(params)
    assert res.killed_pids({"link.lmkd.min_adj": 800}) == (101, 102)
    assert res.killed_pids({"link.lmkd.min_adj": 850}) == (101,)
    assert res.kill_records({"link.lmkd.min_adj": 850}) == p850.lmkd_kill_records
    assert res.kill_records({"link.lmkd.min_adj": 800}) is p800.lmkd_kill_records
    assert res.blocked_reason_counts({"link.lmkd.min_adj": 850}) == {
        "kill_timeout": 2,
        "no_victim": 1,
    }

    # blocked_reason_counts 返回副本：改返回值不影响点，重新查询仍是原字典
    got = res.blocked_reason_counts({"link.lmkd.min_adj": 800})
    assert got == {"kill_timeout": 2}
    got["kill_timeout"] = 99
    got["bogus"] = 1
    assert res.points[0].lmkd_blocked_reason_counts == {"kill_timeout": 2}
    assert res.blocked_reason_counts({"link.lmkd.min_adj": 800}) == {"kill_timeout": 2}


# ---------------------------------------------------------------------------
# 走查 CZ：击杀记录逐字段与 kill_record_dict（CN 底座 link.lmkd.kill_heaviest [True, False]）
# ---------------------------------------------------------------------------


def test_lmkd_detail_kill_records_and_kill_record_dict():
    """走查 CZ：同 adj 900 不等体重 → True 杀 h(303) 1 条记录 / False 按 pid 升序 3 条记录；kill_record_dict 键序固定。"""
    res = run_memcg_global_grid(
        _ci_groups(),
        _cn_members,
        _cn_steps(),
        {"link.lmkd.kill_heaviest": [True, False]},
        config=_ci_config(),
        link=_cn_link(),
        free_kb=500,
    )
    assert res.axis_names == ("link.lmkd.kill_heaviest",)
    assert len(res) == 2
    p_heavy, p_light = res.points

    # True：一刀杀最重的 h(303) 释放 400 → free 400 补满 min 300，1 条记录、没有阻断
    assert p_heavy.lmkd_killed_pids == (303,)
    assert p_heavy.lmkd_kill_records == (_kill(0, 303, "h", 900, 400),)
    assert p_heavy.lmkd_blocked_reason_counts == {}
    # False：同 adj 900 按 pid 升序 301 → 302 → 303 连杀 3 个（冷却 0 才允许同步连杀），都在 ts 0
    assert p_light.lmkd_killed_pids == (301, 302, 303)
    assert p_light.lmkd_kill_records == (
        _kill(0, 301, "l1", 900, 100),
        _kill(0, 302, "l2", 900, 100),
        _kill(0, 303, "h", 900, 400),
    )
    assert p_light.lmkd_blocked_reason_counts == {}
    # 记录与 pid 元组同序；释放量合计 = 该点击杀释放总量（True 400 / False 600，对应 free 终值 400 / 600）
    assert [k.pid for k in p_light.lmkd_kill_records] == list(p_light.lmkd_killed_pids)
    assert sum(k.freed_kb for k in p_heavy.lmkd_kill_records) == 400
    assert sum(k.freed_kb for k in p_light.lmkd_kill_records) == 600

    # kill_record_dict：键序固定 ts_ms / group / pid / name / oom_score_adj / freed_kb / reason
    d = kill_record_dict(p_heavy.lmkd_kill_records[0])
    assert d == _kill_dict(0, 303, "h", 900, 400)
    assert list(d.keys()) == [
        "ts_ms",
        "group",
        "pid",
        "name",
        "oom_score_adj",
        "freed_kb",
        "reason",
    ]
    assert kill_record_dict(p_light.lmkd_kill_records[2]) == _kill_dict(0, 303, "h", 900, 400)

    # detail_rows 的 lmkd_kill_records 就是 kill_record_dict 的列表（顺序 = 击杀顺序）
    rows = res.detail_rows()
    assert rows[0]["lmkd_kills"] == 1 and rows[1]["lmkd_kills"] == 3
    assert rows[0]["lmkd_kill_records"] == [_kill_dict(0, 303, "h", 900, 400)]
    assert rows[1]["lmkd_kill_records"] == [
        _kill_dict(0, 301, "l1", 900, 100),
        _kill_dict(0, 302, "l2", 900, 100),
        _kill_dict(0, 303, "h", 900, 400),
    ]
    assert [r["lmkd_killed_pids"] for r in rows] == [[303], [301, 302, 303]]


# ---------------------------------------------------------------------------
# 走查 DA：kill_timeout 轴的击杀记录时间戳（CI 底座 lmkd_kill_timeout_ms [0, 1000, 2000]）
# ---------------------------------------------------------------------------


def test_lmkd_detail_kill_timeout_axis_records():
    """走查 DA：冷却 0 同步连杀（ts 0 / 0）、1000 跨步杀（ts 0 / 1000）、2000 只杀 1 个被挡 3 步。"""
    res = _run({"link.lmkd.kill_timeout_ms": [0, 1000, 2000]})
    assert res.axis_names == ("link.lmkd.kill_timeout_ms",)
    assert len(res) == 3
    p0, p1000, p2000 = res.points

    # 标量口径与 7.30 走查 CO 一致
    assert res.values("lmkd_kills") == [2, 2, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3]
    assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [0, 2, 3]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 0]

    # 冷却 0：步 1（ts 0）同步连杀 v1(101) → v2(102)，两条记录 ts_ms 都是 0，没有任何阻断
    assert p0.lmkd_killed_pids == (101, 102)
    assert [k.ts_ms for k in p0.lmkd_kill_records] == [0, 0]
    assert p0.lmkd_blocked_reason_counts == {}
    # 冷却 1000 = CI 底座：v1 在 ts 0、v2 冷却解除后 ts 1000；被挡 2 步都是 kill_timeout
    assert p1000.lmkd_killed_pids == (101, 102)
    assert [k.ts_ms for k in p1000.lmkd_kill_records] == [0, 1000]
    assert p1000.lmkd_blocked_reason_counts == {"kill_timeout": 2}
    # 冷却 2000：只杀 v1（ts 0），步 1 / 2 / 3 都被冷却挡住（0 → 500 → 1000 都 < 2000）
    assert p2000.lmkd_killed_pids == (101,)
    assert [k.ts_ms for k in p2000.lmkd_kill_records] == [0]
    assert p2000.lmkd_blocked_reason_counts == {"kill_timeout": 3}

    # 三条记录逐字段（pid / 名称 / adj / 释放量 / reason）
    assert p0.lmkd_kill_records == (
        _kill(0, 101, "v1", 900, 100),
        _kill(0, 102, "v2", 800, 100),
    )
    assert p1000.lmkd_kill_records == (
        _kill(0, 101, "v1", 900, 100),
        _kill(1000, 102, "v2", 800, 100),
    )
    assert p2000.lmkd_kill_records == (_kill(0, 101, "v1", 900, 100),)

    # detail_rows 的 pid 列表 / 原因原字典 / 记录数与点一致
    rows = res.detail_rows()
    assert [r["lmkd_killed_pids"] for r in rows] == [[101, 102], [101, 102], [101]]
    assert [r["lmkd_blocked_reason_counts"] for r in rows] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]
    assert [r["lmkd_kills"] for r in rows] == [2, 2, 1]
    assert [len(r["lmkd_kill_records"]) for r in rows] == [2, 2, 1]
    assert [r["lmkd_kill_records"][0]["ts_ms"] for r in rows] == [0, 0, 0]
    assert rows[0]["lmkd_kill_records"][1]["ts_ms"] == 0
    assert rows[1]["lmkd_kill_records"][1]["ts_ms"] == 1000


# ---------------------------------------------------------------------------
# 走查 DB：detail_rows() 的行键 / 行序 / 与 rows(metrics) 互补 / 副本隔离
# ---------------------------------------------------------------------------


def test_lmkd_detail_rows_shape_order_and_isolation():
    """走查 DB：行键 = 点参数 + 4 个明细键（固定顺序）；行序 = points 顺序；与只出标量的 rows(metrics) 互补；全副本。"""
    res = _run({"link.lmkd.min_adj": [800, 850]})
    rows = res.detail_rows()
    assert isinstance(rows, list) and len(rows) == 2
    for row in rows:
        assert list(row.keys()) == [
            "link.lmkd.min_adj",
            "lmkd_kills",
            "lmkd_killed_pids",
            "lmkd_blocked_reason_counts",
            "lmkd_kill_records",
        ]
    assert rows[0] == {
        "link.lmkd.min_adj": 800,
        "lmkd_kills": 2,
        "lmkd_killed_pids": [101, 102],
        "lmkd_blocked_reason_counts": {"kill_timeout": 2},
        "lmkd_kill_records": [
            _kill_dict(0, 101, "v1", 900, 100),
            _kill_dict(1000, 102, "v2", 800, 100),
        ],
    }
    assert rows[1] == {
        "link.lmkd.min_adj": 850,
        "lmkd_kills": 1,
        "lmkd_killed_pids": [101],
        "lmkd_blocked_reason_counts": {"kill_timeout": 2, "no_victim": 1},
        "lmkd_kill_records": [_kill_dict(0, 101, "v1", 900, 100)],
    }

    # 与只出标量指标的 rows(metrics) 互补：rows 仍只给扁平化指标（不夹带明细键）
    scalar_rows = res.rows(["lmkd_kills", "lmkd_blocked_steps"])
    assert scalar_rows == [
        {"link.lmkd.min_adj": 800, "lmkd_kills": 2, "lmkd_blocked_steps": 2},
        {"link.lmkd.min_adj": 850, "lmkd_kills": 1, "lmkd_blocked_steps": 3},
    ]
    for row in scalar_rows:
        for key in ("lmkd_killed_pids", "lmkd_blocked_reason_counts", "lmkd_kill_records"):
            assert key not in row

    # 返回值是副本：改 detail_rows 的行（嵌套 list / dict / 记录字典）不改点；重新调用仍得到原值
    snapshot = res.detail_rows()
    rows[0]["lmkd_killed_pids"].append(999)
    rows[0]["lmkd_blocked_reason_counts"]["bogus"] = 7
    rows[0]["lmkd_kill_records"].clear()
    rows[1]["lmkd_kill_records"][0]["freed_kb"] = -1
    rows.append({"link.lmkd.min_adj": 999})
    assert res.detail_rows() == snapshot
    assert res.points[0].lmkd_killed_pids == (101, 102)
    assert res.points[0].lmkd_blocked_reason_counts == {"kill_timeout": 2}
    assert len(res.points[1].lmkd_kill_records) == 1
    assert res.kill_records({"link.lmkd.min_adj": 850})[0].freed_kb == 100
    # 点自身字段类型：pid 元组 / 记录元组（不可变）、原因原字典为普通 dict
    assert isinstance(res.points[0].lmkd_killed_pids, tuple)
    assert isinstance(res.points[0].lmkd_kill_records, tuple)
    assert isinstance(res.points[0].lmkd_blocked_reason_counts, dict)


# ---------------------------------------------------------------------------
# 走查 DC：代价-收益扫描的行级明细 + report.detail_rows()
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


def test_lmkd_detail_cost_benefit_rows_and_report_detail_rows():
    """走查 DC：代价-收益 3 行（同 7.31 走查 CT）带明细；report.detail_rows() 16 键；pareto / score 标量口径不变。"""
    report = _ct_scan()
    rows = report.rows
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.kill_timeout_ms",
    )
    assert len(rows) == 3
    assert [r.lmkd_kills for r in rows] == [2, 2, 1]
    assert [r.lmkd_blocked_steps for r in rows] == [0, 2, 3]

    # 行级明细字段（7.32）：与同名 what-if 点完全一致
    assert [r.lmkd_killed_pids for r in rows] == [(101, 102), (101, 102), (101,)]
    assert [r.lmkd_blocked_reason_counts for r in rows] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]
    assert [r.lmkd_kill_records for r in rows] == [
        p.lmkd_kill_records for p in report.grid.points
    ]
    assert [k.ts_ms for k in rows[0].lmkd_kill_records] == [0, 0]
    assert [k.ts_ms for k in rows[1].lmkd_kill_records] == [0, 1000]
    assert [k.ts_ms for k in rows[2].lmkd_kill_records] == [0]

    # 明细不进 _row_summary：不能当 pareto / score 的标量指标
    with pytest.raises(
        ValueError, match="未知的 MemcgGlobalCostBenefitRow 指标 'lmkd_killed_pids'"
    ):
        report.pareto(("lmkd_killed_pids",))
    with pytest.raises(
        ValueError, match="未知的 MemcgGlobalCostBenefitRow 指标 'lmkd_blocked_reason_counts'"
    ):
        report.score({"lmkd_blocked_reason_counts": 1.0})
    with pytest.raises(
        ValueError, match="未知的 MemcgGlobalCostBenefitRow 指标 'lmkd_kill_records'"
    ):
        report.pareto(("lmkd_kill_records",))

    # 7.31 的默认前沿 / 评分口径不变（同 7.31 走查 CT）
    assert report.pareto() == [rows[0]]
    ranked = report.score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})
    assert [r.lmkd_kill_timeout_ms for r, _ in ranked] == [0, 2000, 1000]
    assert [s for _, s in ranked] == [1.0, 1.0, 1.666667]
    assert report.find(500, True, lmkd_kill_timeout_ms=2000) is rows[2]

    # report.detail_rows()：11 个行参数快照 + 5 个明细键 = 16 键，按 rows 顺序
    detail = report.detail_rows()
    assert len(detail) == 3
    for row in detail:
        assert list(row.keys()) == DETAIL_ROW_KEYS
        assert (row["low_kb"], row["protect_low"]) == (500, True)
        assert (row["lmkd_min_adj"], row["lmkd_kill_heaviest"]) == (800, True)
    assert [row["lmkd_kill_timeout_ms"] for row in detail] == [0, 1000, 2000]
    assert [row["lmkd_kills"] for row in detail] == [2, 2, 1]
    assert [row["lmkd_blocked_steps"] for row in detail] == [0, 2, 3]
    assert [row["lmkd_killed_pids"] for row in detail] == [[101, 102], [101, 102], [101]]
    assert [row["lmkd_blocked_reason_counts"] for row in detail] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]
    assert detail[0]["lmkd_kill_records"] == [
        _kill_dict(0, 101, "v1", 900, 100),
        _kill_dict(0, 102, "v2", 800, 100),
    ]
    assert detail[1]["lmkd_kill_records"] == [
        _kill_dict(0, 101, "v1", 900, 100),
        _kill_dict(1000, 102, "v2", 800, 100),
    ]
    assert detail[2]["lmkd_kill_records"] == [_kill_dict(0, 101, "v1", 900, 100)]

    # 副本隔离：改 detail_rows 的返回值不影响 rows / grid
    snapshot = report.detail_rows()
    detail[0]["lmkd_killed_pids"].append(999)
    detail[0]["lmkd_blocked_reason_counts"]["bogus"] = 1
    detail[0]["lmkd_kill_records"].clear()
    detail[1]["lmkd_kill_records"][1]["ts_ms"] = -1
    assert report.detail_rows() == snapshot
    assert rows[0].lmkd_killed_pids == (101, 102)
    assert rows[0].lmkd_blocked_reason_counts == {}
    assert len(rows[0].lmkd_kill_records) == 2
    assert len(report.grid.points[0].lmkd_kill_records) == 2
    assert rows[1].lmkd_kill_records[1].ts_ms == 1000


# ---------------------------------------------------------------------------
# 走查 DD：lmkd=None 零值基线与旧参数 / 默认值向后兼容
# ---------------------------------------------------------------------------


def test_lmkd_detail_cost_benefit_none_baseline_and_defaults():
    """走查 DD：`link.lmkd=None` 时明细为空（代价-收益侧 + what-if 侧）；旧位置参数构造仍可用、默认值互不共享。"""
    # 代价-收益侧 lmkd=None（7.31 走查 CS 的对照）：明细三字段为空，detail_rows 也是空值
    report = run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        config=_ci_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=200,
    )
    assert len(report) == 1
    row = report.rows[0]
    assert (row.lmkd_kills, row.lmkd_blocked_steps) == (0, 0)
    assert (row.free_floor_kb, row.under_min_steps, row.under_min_peak_kb) == (0, 3, 200)
    assert (row.sys_psi_some_avg10, row.sys_psi_full_avg10) == (45.0, 24.0)
    assert row.lmkd_killed_pids == ()
    assert row.lmkd_blocked_reason_counts == {}
    assert row.lmkd_kill_records == ()
    detail = report.detail_rows()
    assert len(detail) == 1
    assert list(detail[0].keys()) == DETAIL_ROW_KEYS
    assert detail[0] == {
        "low_kb": 500,
        "protect_low": True,
        "compress_ms_per_mb": 0.0,
        "swap_cost_some_per_mb": 0.0,
        "zram_compress_ms_per_mb": None,
        "zram_compress_incompressible_ms_per_mb": None,
        "zram_compress_some_per_compress_ms": None,
        "group_compressibility": None,
        "lmkd_min_adj": None,
        "lmkd_kill_timeout_ms": None,
        "lmkd_kill_heaviest": None,
        "lmkd_kills": 0,
        "lmkd_blocked_steps": 0,
        "lmkd_killed_pids": [],
        "lmkd_blocked_reason_counts": {},
        "lmkd_kill_records": [],
    }

    # what-if 侧 lmkd=None 基线（7.30 走查 CQ）：点级明细为空、detail_rows 一行空明细、some 45.0 / full 24.0
    res = _run({"link.low_kb": [500]}, link=GlobalLinkConfig(min_kb=200, low_kb=500))
    point = res.points[0]
    assert point.lmkd_killed_pids == ()
    assert point.lmkd_blocked_reason_counts == {}
    assert point.lmkd_kill_records == ()
    assert res.killed_pids({"link.low_kb": 500}) == ()
    assert res.blocked_reason_counts({"link.low_kb": 500}) == {}
    assert res.kill_records({"link.low_kb": 500}) == ()
    assert res.detail_rows() == [
        {
            "link.low_kb": 500,
            "lmkd_kills": 0,
            "lmkd_killed_pids": [],
            "lmkd_blocked_reason_counts": {},
            "lmkd_kill_records": [],
        }
    ]
    assert res.values("sys_psi_some_avg10") == [45.0]
    assert res.values("sys_psi_full_avg10") == [24.0]

    # 向后兼容：旧位置参数只给 16 个必填字段 → 新增明细字段取默认值
    legacy_row = MemcgGlobalCostBenefitRow(
        500, True, 0, 3, 200, 0, 0, 0, 0.0, 0.0, 0, 0, 45.0, 24.0, 45.0, 24.0
    )
    assert legacy_row.lmkd_kills == 0 and legacy_row.lmkd_min_adj is None
    assert legacy_row.lmkd_killed_pids == ()
    assert legacy_row.lmkd_blocked_reason_counts == {}
    assert legacy_row.lmkd_kill_records == ()
    # default_factory：改一个实例的默认字典不影响另一个新实例的默认字典
    legacy_row.lmkd_blocked_reason_counts["kill_timeout"] = 1
    fresh = MemcgGlobalCostBenefitRow(
        500, True, 0, 3, 200, 0, 0, 0, 0.0, 0.0, 0, 0, 45.0, 24.0, 45.0, 24.0
    )
    assert fresh.lmkd_blocked_reason_counts == {}

    # what-if 点默认值（只给 params / summary 两个必填字段）
    legacy_point = MemcgGlobalWhatIfPoint(
        params={"link.low_kb": 500}, summary={"lmkd_kills": 0}
    )
    assert legacy_point.under_min_steps == ()
    assert legacy_point.lmkd_killed_pids == ()
    assert legacy_point.lmkd_blocked_reason_counts == {}
    assert legacy_point.lmkd_kill_records == ()
    assert legacy_point.first_under_min_step is None
    legacy_point.lmkd_blocked_reason_counts["no_victim"] = 2
    other_point = MemcgGlobalWhatIfPoint(
        params={"link.low_kb": 500}, summary={"lmkd_kills": 0}
    )
    assert other_point.lmkd_blocked_reason_counts == {}


# ---------------------------------------------------------------------------
# 走查 DE：明细字段不是标量指标、访问器报错路径、基准 lmkd=None 守卫、非 LMKD 轴网格
# ---------------------------------------------------------------------------


def test_lmkd_detail_validation_and_error_paths():
    """走查 DE：明细不能进 values；访问器都走 find 的报错；lmkd=None 扫 LMKD 轴的网格守卫保留 __cause__；非 LMKD 轴照常出明细。"""
    res = _run({"link.lmkd.min_adj": [800, 850]})

    # 1) 明细字段仍不是标量指标：metric_value 不认
    with pytest.raises(ValueError, match="未知指标 'lmkd_killed_pids'"):
        res.values("lmkd_killed_pids")
    with pytest.raises(ValueError, match="未知指标 'lmkd_blocked_reason_counts'"):
        res.values("lmkd_blocked_reason_counts")
    with pytest.raises(ValueError, match="未知指标 'lmkd_kill_records'"):
        res.values("lmkd_kill_records")
    with pytest.raises(ValueError, match="未知指标 'lmkd_killed_pids'"):
        res.best("lmkd_killed_pids")

    # 2) 访问器都委托 find(params)：部分匹配不唯一 → ValueError（提示补全剩余轴）
    for call in (res.killed_pids, res.blocked_reason_counts, res.kill_records):
        with pytest.raises(
            ValueError, match="匹配到 2 个点，请补全其余轴: link.lmkd.min_adj"
        ):
            call({})
    # 轴不属于本网格 → ValueError("未知轴 ...")
    with pytest.raises(ValueError, match=r"未知轴 'link\.zram_compress\.order'"):
        res.killed_pids({"link.zram_compress.order": "adj"})
    # 取值不在网格里 → KeyError
    with pytest.raises(KeyError):
        res.killed_pids({"link.lmkd.min_adj": 999})
    with pytest.raises(KeyError):
        res.kill_records({"link.lmkd.min_adj": 999})
    with pytest.raises(KeyError):
        res.blocked_reason_counts({"link.lmkd.min_adj": 999})

    # 3) 基准 link.lmkd=None 扫 link.lmkd.* 轴：网格首个点报「参数组合 … 非法」，__cause__ 保留原始 ValueError
    with pytest.raises(
        ValueError,
        match=r"参数组合 \{link\.lmkd\.min_adj=800\} 非法: link\.lmkd\.\* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）",
    ) as exc:
        _run({"link.lmkd.min_adj": [800]}, link=GlobalLinkConfig(min_kb=200, low_kb=500))
    assert isinstance(exc.value.__cause__, ValueError)
    assert "需要 base link 已配置 lmkd" in str(exc.value.__cause__)

    # 4) 非法取值也走同一包装（kill_heaviest 必须 bool）
    with pytest.raises(
        ValueError,
        match=r"参数组合 \{link\.lmkd\.kill_heaviest=1\} 非法: kill_heaviest 必须是 bool",
    ):
        _run({"link.lmkd.kill_heaviest": [1]})

    # 5) 网格里没有 LMKD 轴时，明细照常输出（基准 link.lmkd 透传到每个点）
    plain = _run({"link.low_kb": [500]})
    assert plain.detail_rows() == [
        {
            "link.low_kb": 500,
            "lmkd_kills": 2,
            "lmkd_killed_pids": [101, 102],
            "lmkd_blocked_reason_counts": {"kill_timeout": 2},
            "lmkd_kill_records": [
                _kill_dict(0, 101, "v1", 900, 100),
                _kill_dict(1000, 102, "v2", 800, 100),
            ],
        }
    ]
    assert plain.killed_pids({"link.low_kb": 500}) == (101, 102)
    assert plain.blocked_reason_counts({"link.low_kb": 500}) == {"kill_timeout": 2}
    assert [k.pid for k in plain.kill_records({"link.low_kb": 500})] == [101, 102]
