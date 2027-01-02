"""整机联动 LMKD 击杀跨点汇总视图（按 pid 聚合 / 击杀时间轴，knowledge/04 第 4.18 节，7.33）。

覆盖：`memcg_global_whatif` 新增的模块级纯函数 `aggregate_kills_by_pid(point_kills)` /
`aggregate_kill_timeline(point_kills)`、键序常量 `KILLS_BY_PID_KEYS` / `KILL_TIMELINE_KEYS`、
`MemcgGlobalWhatIfResult.kills_by_pid()` / `kill_timeline()` 与 `memcg_global_cost_benefit` 报告的同名方法
（`MemcgGlobalCostBenefitReport.kills_by_pid()` / `kill_timeline()`，取自 `rows[*].lmkd_kill_records`）：

- 走查 DF：CI 底座 `link.lmkd.min_adj [800, 850]`（走查 CY 网格）的按 pid 聚合与击杀时间轴；
- 走查 DG：CI 底座 `link.lmkd.kill_timeout_ms [0, 1000, 2000]`（走查 DA 网格）的跨点累计、时间轴归并；
- 走查 DH：CN 底座 `link.lmkd.kill_heaviest [True, False]`（走查 CZ 网格）的首次被杀顺序与 pids 去重保序；
- 走查 DI：代价-收益扫描 `lmkd_kill_timeout_ms` 3 行（走查 DC 网格）的报告方法与 `grid` 逐字段一致；
- 走查 DJ：`link.lmkd=None` 零值基线（what-if 侧 + 代价-收益侧）与空输入；
- 走查 DK：多组记录的模块级纯函数（组名 / 首次出现顺序 / 去重 / 返回值副本隔离 / 生成器入参）。

数值全部由 `memcg_global_whatif.py` / `memcg_global_cost_benefit.py` 的确定性规则手算（与 7.29 走查 CI /
7.32 走查 CY ~ DE 同底座），不依赖 pytest 以外任何库。
"""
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
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan
from sysperf.memcg_global_whatif import (
    KILLS_BY_PID_KEYS,
    KILL_TIMELINE_KEYS,
    aggregate_kill_timeline,
    aggregate_kills_by_pid,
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


def _raw_kill(ts_ms, group, pid, name, adj, freed_kb):
    """任意组名的 `GlobalLinkKill` 速记（reason 恒 lmkd_under_min，7.33 汇总视图不看 reason）。"""
    return GlobalLinkKill(
        ts_ms=ts_ms,
        group=group,
        pid=pid,
        name=name,
        oom_score_adj=adj,
        freed_kb=freed_kb,
        reason=LMKD_UNDER_MIN_REASON,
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


# ---------------------------------------------------------------------------
# 走查 DF：CI 底座 link.lmkd.min_adj [800, 850]（走查 CY 网格）的按 pid 聚合与时间轴
# ---------------------------------------------------------------------------


def test_kill_summary_whatif_kills_by_pid_and_timeline():
    """走查 DF：800 点杀 101@0 + 102@1000，850 点杀 101@0 → 101 跨点 2 刀 / ts (0, 0)，102 跨点 1 刀。"""
    assert KILLS_BY_PID_KEYS == (
        "pid",
        "name",
        "group",
        "oom_score_adj",
        "kills",
        "freed_kb_total",
        "ts_ms",
    )
    assert KILL_TIMELINE_KEYS == ("ts_ms", "kills", "freed_kb_total", "pids", "points")

    res = _run({"link.lmkd.min_adj": [800, 850]})
    assert res.axis_names == ("link.lmkd.min_adj",)
    assert len(res) == 2

    # ---- kills_by_pid：键按首次被杀的先后 [101, 102]（不是按 pid 排序）；条目键序固定 ----
    by_pid = res.kills_by_pid()
    assert isinstance(by_pid, dict)
    assert list(by_pid) == [101, 102]
    assert by_pid[101] == _pid_entry(101, "v1", 900, 2, 200, (0, 0))
    assert by_pid[102] == _pid_entry(102, "v2", 800, 1, 100, (1000,))
    for entry in by_pid.values():
        assert list(entry.keys()) == list(KILLS_BY_PID_KEYS)
        assert isinstance(entry["ts_ms"], tuple)
        assert len(entry["ts_ms"]) == entry["kills"]
    # 跨点累计与点级标量口径对齐：Σ kills = Σ 点 lmkd_kills（2 + 1 = 3），freed 合计 300；
    # 101 在 7.29 走查 CI 里是「先杀」的那个（ts 0），102 是冷却 1000 解除后 ts 1000 被杀的那个
    assert sum(e["kills"] for e in by_pid.values()) == 3
    assert res.values("lmkd_kills") == [2, 1]
    assert sum(e["freed_kb_total"] for e in by_pid.values()) == 300
    assert by_pid[101]["ts_ms"] == (0, 0)  # 两个点都在 ts 0 杀 v1
    assert by_pid[102]["ts_ms"] == (1000,)  # 只有 800 点在 ts 1000 杀 v2

    # ---- kill_timeline：ts 升序 2 条；ts 0 两点都杀 101（kills 2 / points 2 / pids 只列一次）----
    timeline = res.kill_timeline()
    assert isinstance(timeline, list)
    assert timeline == [
        _tl_entry(0, 2, 200, (101,), 2),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    for row in timeline:
        assert list(row.keys()) == list(KILL_TIMELINE_KEYS)
        assert isinstance(row["pids"], tuple)
    assert [row["ts_ms"] for row in timeline] == [0, 1000]
    assert sum(row["kills"] for row in timeline) == 3
    assert sum(row["freed_kb_total"] for row in timeline) == 300
    assert sum(row["points"] for row in timeline) == 3  # ts 0 两个点 + ts 1000 一个点
    assert timeline[0]["pids"] == (101,)  # 去重：101 在两个点都被杀，只列一次
    assert timeline[1]["pids"] == (102,)

    # ---- 返回值是全新对象：改 by_pid / timeline 不影响结果对象与下一次调用 ----
    snapshot_pid = res.kills_by_pid()
    snapshot_tl = res.kill_timeline()
    assert snapshot_pid == by_pid
    assert snapshot_tl == timeline
    by_pid[101]["kills"] = 99
    by_pid[101]["ts_ms"] = ()
    by_pid[102]["name"] = "bogus"
    by_pid.clear()
    timeline[0]["pids"] = ()
    timeline[0]["kills"] = -1
    timeline.clear()
    assert res.kills_by_pid() == snapshot_pid
    assert res.kill_timeline() == snapshot_tl
    # 点是 frozen dataclass：内部元组不被改写
    assert res.points[0].lmkd_killed_pids == (101, 102)
    assert len(res.points[1].lmkd_kill_records) == 1


# ---------------------------------------------------------------------------
# 走查 DG：CI 底座 link.lmkd.kill_timeout_ms [0, 1000, 2000]（走查 DA 网格）的跨点累计与时间轴归并
# ---------------------------------------------------------------------------


def test_kill_summary_kill_timeout_axis_counts():
    """走查 DG：冷却 0 同步连杀（ts 0 / 0）、1000 跨步杀（ts 0 / 1000）、2000 只杀 1 个 → 跨 3 点汇总。"""
    res = _run({"link.lmkd.kill_timeout_ms": [0, 1000, 2000]})
    assert res.axis_names == ("link.lmkd.kill_timeout_ms",)
    assert len(res) == 3
    # 点级口径与 7.32 走查 DA 一致
    assert res.values("lmkd_kills") == [2, 2, 1]

    # ---- kills_by_pid：101 三个点都杀（ts 0 / 0 / 0），102 只在冷却 0（ts 0）与 1000（ts 1000）被杀 ----
    by_pid = res.kills_by_pid()
    assert list(by_pid) == [101, 102]
    assert by_pid[101] == _pid_entry(101, "v1", 900, 3, 300, (0, 0, 0))
    assert by_pid[102] == _pid_entry(102, "v2", 800, 2, 200, (0, 1000))
    assert sum(e["kills"] for e in by_pid.values()) == 5  # 2 + 2 + 1
    assert sum(e["freed_kb_total"] for e in by_pid.values()) == 500

    # ---- kill_timeline：ts 0 三个点都有击杀（点 0 连杀 2 刀、点 1 / 点 2 各 1 刀）→ kills 4 / points 3 ----
    timeline = res.kill_timeline()
    assert timeline == [
        _tl_entry(0, 4, 400, (101, 102), 3),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    assert sum(row["kills"] for row in timeline) == 5
    assert sum(row["freed_kb_total"] for row in timeline) == 500
    # 两个视图互相自洽：kills 合计一致，ts 集合一致
    assert sum(row["kills"] for row in timeline) == sum(e["kills"] for e in by_pid.values())
    assert [row["ts_ms"] for row in timeline] == sorted(by_pid[102]["ts_ms"])
    # ts 0 的 pids 按首次出现顺序（101 先于 102），不是按 pid 排序的巧合
    assert timeline[0]["pids"] == (101, 102)
    # 「跨点被杀次数 = 杀过它的网格点数」：102 被杀 2 次对应点 0 与点 1
    assert by_pid[102]["kills"] == 2
    assert sum(1 for p in res.points if 102 in p.lmkd_killed_pids) == 2


# ---------------------------------------------------------------------------
# 走查 DH：CN 底座 link.lmkd.kill_heaviest [True, False]（走查 CZ 网格）的首次被杀顺序与 pids 去重保序
# ---------------------------------------------------------------------------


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


def test_kill_summary_kill_heaviest_axis_and_first_kill_order():
    """走查 DH：True 点杀 h(303) 1 刀；False 点按 pid 升序 301 → 302 → 303 连杀 3 刀 → 首次出现顺序 303, 301, 302。"""
    res = _cn_scan()
    assert res.axis_names == ("link.lmkd.kill_heaviest",)
    assert res.values("lmkd_kills") == [1, 3]

    # ---- kills_by_pid：外层键序 = 网格里首次被杀的先后（True 点先杀 303，再是 False 点的 301 / 302）----
    by_pid = res.kills_by_pid()
    assert list(by_pid) == [303, 301, 302]
    assert by_pid[303] == _pid_entry(303, "h", 900, 2, 800, (0, 0))
    assert by_pid[301] == _pid_entry(301, "l1", 900, 1, 100, (0,))
    assert by_pid[302] == _pid_entry(302, "l2", 900, 1, 100, (0,))
    # 303 在 True / False 两个点都被杀（400 + 400 = 800）；301 / 302 只在 False 点被杀
    assert by_pid[303]["freed_kb_total"] == 800
    assert sum(e["kills"] for e in by_pid.values()) == 4
    assert sum(e["freed_kb_total"] for e in by_pid.values()) == 1000

    # ---- kill_timeline：所有击杀都在 ts 0 → 只 1 条：kills 4 / freed 1000 / pids (303, 301, 302) / points 2 ----
    timeline = res.kill_timeline()
    assert timeline == [_tl_entry(0, 4, 1000, (303, 301, 302), 2)]
    assert timeline[0]["pids"] == (303, 301, 302)  # 303 在两个点都出现但去重保序只列一次
    assert timeline[0]["kills"] == 4  # True 点 1 刀 + False 点 3 刀
    assert timeline[0]["points"] == 2  # 同一点同一步连杀 3 刀只算 1 个点
    assert len(res.kill_timeline()) == 1  # ts 0 之外没有击杀
    # 点级记录与汇总口径互相自洽
    assert sum(len(p.lmkd_kill_records) for p in res.points) == 4
    assert sum(k.freed_kb for p in res.points for k in p.lmkd_kill_records) == 1000


# ---------------------------------------------------------------------------
# 走查 DI：代价-收益扫描 lmkd_kill_timeout_ms 3 行（走查 DC 网格）的报告方法与 grid 逐字段一致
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


def test_kill_summary_cost_benefit_report_delegation():
    """走查 DI：report.kills_by_pid() / report.kill_timeline() 取自 rows，与 report.grid 的同名视图逐字段一致。"""
    report = _ct_scan()
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.kill_timeout_ms",
    )
    assert len(report.rows) == 3
    assert [r.lmkd_kills for r in report.rows] == [2, 2, 1]
    assert [len(r.lmkd_kill_records) for r in report.rows] == [2, 2, 1]

    by_pid = report.kills_by_pid()
    assert list(by_pid) == [101, 102]
    assert by_pid[101] == _pid_entry(101, "v1", 900, 3, 300, (0, 0, 0))
    assert by_pid[102] == _pid_entry(102, "v2", 800, 2, 200, (0, 1000))
    # 行 ↔ 点 1:1：报告视图与底层 what-if 网格的同名视图逐字段一致（另起新对象，不共享引用）
    assert by_pid == report.grid.kills_by_pid()
    assert by_pid is not report.grid.kills_by_pid()

    timeline = report.kill_timeline()
    assert timeline == [
        _tl_entry(0, 4, 400, (101, 102), 3),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    assert timeline == report.grid.kill_timeline()
    assert sum(row["kills"] for row in timeline) == 5
    assert sum(row["freed_kb_total"] for row in timeline) == 500
    assert sum(e["kills"] for e in by_pid.values()) == 5

    # 7.31 / 7.32 的标量口径不变：默认前沿仍是 rows[0]，评分顺序与 7.31 走查 CT 一致
    assert report.pareto() == [report.rows[0]]
    ranked = report.score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})
    assert [r.lmkd_kill_timeout_ms for r, _ in ranked] == [0, 2000, 1000]

    # 副本隔离：改报告视图的返回值不影响 rows / grid，重新调用仍是原值
    snapshot_pid = report.kills_by_pid()
    snapshot_tl = report.kill_timeline()
    by_pid[101]["kills"] = 0
    by_pid.pop(102)
    timeline[0]["pids"] = ()
    timeline.clear()
    assert report.kills_by_pid() == snapshot_pid
    assert report.kill_timeline() == snapshot_tl
    assert report.rows[0].lmkd_killed_pids == (101, 102)
    assert len(report.grid.points[0].lmkd_kill_records) == 2


# ---------------------------------------------------------------------------
# 走查 DJ：link.lmkd=None 零值基线（what-if 侧 + 代价-收益侧）与空输入
# ---------------------------------------------------------------------------


def test_kill_summary_none_baseline_and_empty_inputs():
    """走查 DJ：没有 LMKD（link.lmkd=None）→ 没有任何击杀记录 → kills_by_pid() == {}、kill_timeline() == []。"""
    plain_link = GlobalLinkConfig(min_kb=200, low_kb=500)

    # what-if 侧 lmkd=None（7.30 走查 CQ / 7.32 走查 DD 同底座）：点级记录为空
    plain = _run({"link.low_kb": [500]}, link=plain_link)
    assert plain.points[0].lmkd_kill_records == ()
    assert plain.kills_by_pid() == {}
    assert plain.kill_timeline() == []
    # 空视图不影响标量口径（7.30 走查 CQ：some 45.0 / full 24.0）
    assert plain.values("sys_psi_some_avg10") == [45.0]
    assert plain.values("sys_psi_full_avg10") == [24.0]

    # 代价-收益侧 lmkd=None（7.31 走查 CS / 7.32 走查 DD 同底座）：同样为空
    report = run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        config=_ci_config(),
        link=plain_link,
        free_kb=200,
    )
    assert len(report.rows) == 1
    assert report.rows[0].lmkd_kill_records == ()
    assert report.kills_by_pid() == {}
    assert report.kill_timeline() == []
    assert report.grid.kills_by_pid() == {}
    assert report.grid.kill_timeline() == []

    # 模块级纯函数：空输入 / 只有空序列 → {} / []
    assert aggregate_kills_by_pid([]) == {}
    assert aggregate_kill_timeline([]) == []
    assert aggregate_kills_by_pid([(), ()]) == {}
    assert aggregate_kill_timeline([(), ()]) == []
    # 入参是 iterable（生成器也能用，只遍历一次）
    assert aggregate_kills_by_pid(iter([(), ()])) == {}
    assert aggregate_kill_timeline(x for x in [(), ()]) == []
    assert aggregate_kills_by_pid(((),)) == {}
    assert aggregate_kill_timeline(((),)) == []


# ---------------------------------------------------------------------------
# 走查 DK：多组记录的模块级纯函数（组名 / 首次出现顺序 / 去重 / 副本隔离 / 列表入参）
# ---------------------------------------------------------------------------


def test_kill_summary_aggregate_helpers_multi_group_and_isolation():
    """走查 DK：两组记录（app + bg）——组名随首次出现值、pid 顺序按首次被杀、时间轴跨点去重、返回值互不共享。"""
    point_a = (
        _raw_kill(0, "app", 101, "v1", 900, 100),
        _raw_kill(0, "bg", 201, "w1", 950, 300),
    )
    point_b = (
        _raw_kill(0, "app", 101, "v1", 900, 100),
        _raw_kill(500, "app", 102, "v2", 800, 50),
    )
    point_c = ()  # 没有击杀的点不参与聚合，但占一个网格点序号

    by_pid = aggregate_kills_by_pid([point_a, point_b, point_c])
    assert isinstance(by_pid, dict)
    assert list(by_pid) == [101, 201, 102]  # 首次被杀的先后，跨组混排
    assert list(by_pid[101].keys()) == list(KILLS_BY_PID_KEYS)
    assert by_pid[101] == _pid_entry(101, "v1", 900, 2, 200, (0, 0))
    assert by_pid[201] == _pid_entry(201, "w1", 950, 1, 300, (0,), group="bg")
    assert by_pid[102] == _pid_entry(102, "v2", 800, 1, 50, (500,))

    timeline = aggregate_kill_timeline([point_a, point_b, point_c])
    assert timeline == [
        _tl_entry(0, 3, 500, (101, 201), 2),
        _tl_entry(500, 1, 50, (102,), 1),
    ]
    assert list(timeline[0].keys()) == list(KILL_TIMELINE_KEYS)
    # ts 0：点 a 两刀（101 app / 201 bg）+ 点 b 一刀（101 app）= 3 刀、500 kB；points 只数有击杀的 2 个点（空点 c 不算）
    assert timeline[0]["kills"] == 3
    assert timeline[0]["freed_kb_total"] == 500
    assert timeline[0]["pids"] == (101, 201)
    assert timeline[0]["points"] == 2

    # 列表入参同样支持（不要求 tuple）
    as_lists = [[k for k in point_a], [k for k in point_b], []]
    assert aggregate_kills_by_pid(as_lists) == by_pid
    assert aggregate_kill_timeline(as_lists) == timeline

    # 返回值是全新对象：改返回值不影响再次计算；两次调用的结果互不共享
    snapshot_pid = aggregate_kills_by_pid([point_a, point_b])
    snapshot_tl = aggregate_kill_timeline([point_a, point_b])
    by_pid[101]["kills"] = 99
    by_pid[101]["ts_ms"] = ()
    by_pid[201]["group"] = "bogus"
    timeline[0]["pids"] = ()
    timeline[0]["kills"] = -1
    timeline.append(_tl_entry(-1, 0, 0, (), 0))
    assert aggregate_kills_by_pid([point_a, point_b]) == snapshot_pid
    assert aggregate_kill_timeline([point_a, point_b]) == snapshot_tl

    # 输入序列不被改写（记录不可变、序列顺序 / 长度不变）
    assert [k.pid for k in point_a] == [101, 201]
    assert [k.freed_kb for k in point_b] == [100, 50]
    assert point_c == ()
