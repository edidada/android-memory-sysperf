"""整机联动跨点视图的阻断原因 × 参数轴透视（knowledge/04 第 4.23 节，7.38）。

覆盖新模块 `memcg_global_reason_pivot`（`pivot_blocked_reasons`）、`MemcgGlobalWhatIfResult.blocked_reason_pivot(axes)`
与 `MemcgGlobalCostBenefitReport.blocked_reason_pivot(axes)`：

- 走查 EK：what-if CP 2×2 网格（`min_adj [800, 850] × kill_timeout_ms [0, 1000]`）：单轴透视（行 = 原因、列 = 轴
  取值）、两轴透视（列 = 轴取值组合）、轴序颠倒（列序按 axes 给定顺序）、另一单轴、每列对账（列合计 == 该列点的
  被挡步数之和）、各原因列合计 == `blocked_reasons()[r]["steps"]`、键序（原因首次出现 / 列 product 顺序）、副本隔离；
- 走查 EL：`min_adj [750, 800, 850]` 单轴网格的透视，以及子网格（`subset` / `slice_grid`）上的透视——列随子网格
  `axis_values` 收窄、只含子网格的点，原网格不变；
- 走查 EM：零阻断基线（CN 底座 `kill_heaviest [True, False]`、`lmkd=None` 的 1 点网格、其子网格）→ `{}`，
  每次调用都返回新字典；
- 走查 EN：代价-收益报告的 `blocked_reason_pivot`（DI 3 行报告：`lmkd_kill_timeout_ms (0, 1000, 2000)`），
  与 `report.grid.blocked_reason_pivot` 逐字段一致（不同对象）；单轴 low / protect、两轴、三轴；与
  `report.blocked_reasons()` 对账；子报告 `subset` / `slice_grid` 列收窄；`lmkd=None` 基线报告 → `{}`；
- 走查 EO：校验与报错文案（单个字符串 axes / bytes / 映射 / 空序列 / 空元组 / 本网格没有的轴 / 无法解析的轴 /
  归一后重复 ×2），错误不修改原结果；
- 走查 EP：纯函数 `pivot_blocked_reasons`（`SimpleNamespace` 假点、`canonicalize=str.upper`、默认 / 自定义
  `reason_counts` 回调、count <= 0 忽略、原因首次出现顺序、非笛卡尔点集列补 0、不在 `axis_values` 展开列里的点
  整点跳过、空点集 / 空生成器 → `{}`、生成器 `points`、副本隔离）。

数值全部由 `memcg_global_reason_pivot.py` / `memcg_global_whatif.py` / `memcg_global_cost_benefit.py` 的确定性规则
给出（与 7.29 走查 CI / 7.30 走查 CN / 7.35 走查 CM·CP·DI·CN 同底座）；断言只看列展开 / 补零 / 合计对账 / 键序 /
副本隔离等结构不变量，不依赖 pytest 以外任何库。
"""
from types import SimpleNamespace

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
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan
from sysperf.memcg_global_reason_pivot import pivot_blocked_reasons
from sysperf.memcg_global_whatif import run_memcg_global_grid

MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
HEAVIEST = "link.lmkd.kill_heaviest"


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


def _run(axes, *, link=None, free_kb=200):
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        axes,
        config=_ci_config(),
        link=link if link is not None else _ci_link(),
        free_kb=free_kb,
    )


def _cp_scan():
    """走查 CP / DR 的 2×2 网格：min_adj [800, 850] × kill_timeout_ms [0, 1000]（点序 (800,0)(800,1000)(850,0)(850,1000)）。"""
    return _run({MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]})


def _cm_scan():
    """走查 CM / DS 的单轴网格：min_adj [750, 800, 850]（kill_timeout_ms 取底座 1000）。"""
    return _run({MIN_ADJ: [750, 800, 850]})


# ---------------------------------------------------------------------------
# CN 底座（7.30 走查 CN / 7.36 走查 DZ）：三个 adj 900 的候选，体重 100 / 100 / 400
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
        {HEAVIEST: [True, False]},
        config=_ci_config(),
        link=_cn_link(),
        free_kb=500,
    )


# ---------------------------------------------------------------------------
# 代价-收益报告底座（7.35 走查 DI / DV）
# ---------------------------------------------------------------------------


def _ct_report():
    """DI 报告：low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000) 3 行。"""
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
    """lmkd=None 基线报告：只有 low (500,) × protect (True,) 1 行。"""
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
# 走查 EK：what-if 4 点网格上的阻断原因 × 参数轴透视
# ---------------------------------------------------------------------------


def test_blocked_reason_pivot_whatif_cp_grid():
    """走查 EK：CP 2×2 网格（4 点）的阻断原因透视——单轴 / 两轴 / 轴序颠倒 / 对账 / 键序 / 副本隔离。"""
    res = _cp_scan()
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert len(res) == 4
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert [dict(p.lmkd_blocked_reason_counts) for p in res.points] == [
        {},
        {"kill_timeout": 2},
        {"no_victim": 3},
        {"kill_timeout": 2, "no_victim": 1},
    ]

    # 单轴透视：外层 = 原因（首次出现顺序），内层 = 轴取值元组（axis_values 顺序），每列补 0
    by_min = res.blocked_reason_pivot([MIN_ADJ])
    assert list(by_min.keys()) == ["kill_timeout", "no_victim"]
    assert by_min == {
        "kill_timeout": {(800,): 2, (850,): 2},
        "no_victim": {(800,): 0, (850,): 4},
    }
    for cells in by_min.values():
        assert list(cells.keys()) == [(800,), (850,)]

    # 两轴透视：列按 axes 给定顺序做 product（第 1 个轴最外层）
    two = res.blocked_reason_pivot([MIN_ADJ, TIMEOUT])
    assert list(two.keys()) == ["kill_timeout", "no_victim"]
    assert list(two["kill_timeout"].keys()) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert two == {
        "kill_timeout": {(800, 0): 0, (800, 1000): 2, (850, 0): 0, (850, 1000): 2},
        "no_victim": {(800, 0): 0, (800, 1000): 0, (850, 0): 3, (850, 1000): 1},
    }

    # 轴序颠倒 → 列序随 axes 给定顺序变化，数值不变
    rev = res.blocked_reason_pivot([TIMEOUT, MIN_ADJ])
    assert list(rev.keys()) == ["kill_timeout", "no_victim"]
    assert list(rev["no_victim"].keys()) == [(0, 800), (0, 850), (1000, 800), (1000, 850)]
    assert rev["kill_timeout"] == {(0, 800): 0, (0, 850): 0, (1000, 800): 2, (1000, 850): 2}
    assert rev["no_victim"] == {(0, 800): 0, (0, 850): 3, (1000, 800): 0, (1000, 850): 1}

    # 另一单轴：timeout 列
    by_timeout = res.blocked_reason_pivot([TIMEOUT])
    assert by_timeout == {
        "kill_timeout": {(0,): 0, (1000,): 4},
        "no_victim": {(0,): 3, (1000,): 1},
    }
    assert list(by_timeout["no_victim"].keys()) == [(0,), (1000,)]

    # 对账 1：各原因的列合计 == blocked_reasons()[原因]["steps"]；全部列 == 全网格被挡步数
    agg = res.blocked_reasons()
    assert list(agg.keys()) == list(two.keys()) == ["kill_timeout", "no_victim"]
    for reason, cells in two.items():
        assert sum(cells.values()) == agg[reason]["steps"]
    assert agg["kill_timeout"]["steps"] == 4
    assert agg["no_victim"]["steps"] == 4
    total = sum(sum(c.values()) for c in two.values())
    assert total == sum(res.values("lmkd_blocked_steps")) == 8

    # 对账 2：每一列（原因合计）== 该列所有点的 lmkd_blocked_steps 之和
    col_totals = {}
    for point in res.points:
        col = (point.params[MIN_ADJ],)
        col_totals[col] = col_totals.get(col, 0) + point.summary["lmkd_blocked_steps"]
    assert col_totals == {
        (800,): by_min["kill_timeout"][(800,)] + by_min["no_victim"][(800,)],
        (850,): by_min["kill_timeout"][(850,)] + by_min["no_victim"][(850,)],
    }
    assert col_totals == {(800,): 2, (850,): 6}

    # 副本隔离：改返回值不影响 points 与下一次调用
    snap = res.blocked_reason_pivot([MIN_ADJ])
    by_min["kill_timeout"][(800,)] = 99
    by_min["no_victim"].clear()
    assert res.blocked_reason_pivot([MIN_ADJ]) == snap
    assert res.blocked_reason_pivot([MIN_ADJ]) is not snap
    assert res.points[1].lmkd_blocked_reason_counts == {"kill_timeout": 2}
    assert res.points[3].lmkd_blocked_reason_counts == {"kill_timeout": 2, "no_victim": 1}


# ---------------------------------------------------------------------------
# 走查 EL：单轴网格与子网格（subset / slice_grid）上的透视
# ---------------------------------------------------------------------------


def test_blocked_reason_pivot_min_adj_axis_and_subgrid():
    """走查 EL：CM 单轴网格（min_adj 3 档）透视；subset / slice_grid 子网格列随 axis_values 收窄、只含子网格的点。"""
    res = _cm_scan()
    assert res.axis_names == (MIN_ADJ,)
    assert len(res) == 3
    assert res.values("lmkd_blocked_steps") == [2, 2, 3]

    full = res.blocked_reason_pivot([MIN_ADJ])
    assert list(full.keys()) == ["kill_timeout", "no_victim"]
    assert full == {
        "kill_timeout": {(750,): 2, (800,): 2, (850,): 2},
        "no_victim": {(750,): 0, (800,): 0, (850,): 1},
    }
    assert list(full["kill_timeout"].keys()) == [(750,), (800,), (850,)]
    assert {reason: sum(cells.values()) for reason, cells in full.items()} == {
        "kill_timeout": 6,
        "no_victim": 1,
    }
    agg = res.blocked_reasons()
    assert {reason: agg[reason]["steps"] for reason in agg} == {"kill_timeout": 6, "no_victim": 1}

    # 子网格 subset(min_adj=850)：列收窄成 (850,)，只含 850 那个点的阻断
    sub850 = res.subset({MIN_ADJ: 850})
    assert sub850.axis_values == {MIN_ADJ: (850,)}
    assert sub850.blocked_reason_pivot([MIN_ADJ]) == {
        "kill_timeout": {(850,): 2},
        "no_victim": {(850,): 1},
    }

    # 切片 slice_grid(min_adj=[750, 850])：只留两列，800 列消失
    sliced = res.slice_grid({MIN_ADJ: [750, 850]})
    assert sliced.axis_values == {MIN_ADJ: (750, 850)}
    assert sliced.blocked_reason_pivot([MIN_ADJ]) == {
        "kill_timeout": {(750,): 2, (850,): 2},
        "no_victim": {(750,): 0, (850,): 1},
    }

    # 切片到 750 一档：只含该档真实出现过的原因（kill_timeout），子网格里没出现的 no_victim 不产生原因行
    low_only = res.slice_grid({MIN_ADJ: [750]})
    assert low_only.blocked_reason_pivot([MIN_ADJ]) == {"kill_timeout": {(750,): 2}}

    # 原网格不变
    assert res.blocked_reason_pivot([MIN_ADJ]) == full


# ---------------------------------------------------------------------------
# 走查 EM：零阻断基线
# ---------------------------------------------------------------------------


def test_blocked_reason_pivot_zero_baseline():
    """走查 EM：CN bool 轴底座 / lmkd=None 的 1 点网格 / 各自子网格的透视都退化为 `{}`，每次都是新字典。"""
    cn = _cn_scan()
    assert len(cn) == 2
    assert cn.blocked_reasons() == {}
    first = cn.blocked_reason_pivot([HEAVIEST])
    assert first == {}
    assert cn.blocked_reason_pivot([HEAVIEST]) is not first
    sub_heavy = cn.subset({HEAVIEST: True})
    assert len(sub_heavy) == 1
    assert sub_heavy.blocked_reason_pivot([HEAVIEST]) == {}

    plain = _run({"link.low_kb": [500]}, link=GlobalLinkConfig(min_kb=200, low_kb=500))
    assert len(plain) == 1
    p1 = plain.blocked_reason_pivot(["link.low_kb"])
    assert p1 == {}
    assert plain.blocked_reason_pivot(["link.low_kb"]) is not p1


# ---------------------------------------------------------------------------
# 走查 EN：代价-收益报告侧的阻断原因透视
# ---------------------------------------------------------------------------


def test_blocked_reason_pivot_cost_benefit_report():
    """走查 EN：DI 3 行报告的 blocked_reason_pivot——与 grid 同口径、单 / 两 / 三轴、与 blocked_reasons 对账、子报告收窄。"""
    report = _ct_report()
    assert len(report) == 3
    assert report.axis_names == (
        "link.low_kb",
        "link.protect_low",
        "link.lmkd.kill_timeout_ms",
    )
    assert [r.lmkd_blocked_reason_counts for r in report.rows] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]

    # 单轴 kill_timeout_ms：0 / 1000 / 2000 三列，只有 kill_timeout 一个原因行
    by_timeout = report.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"])
    assert list(by_timeout.keys()) == ["kill_timeout"]
    assert by_timeout == {"kill_timeout": {(0,): 0, (1000,): 2, (2000,): 3}}
    assert list(by_timeout["kill_timeout"].keys()) == [(0,), (1000,), (2000,)]

    # 与 grid 层同名透视逐字段一致，但是不同对象
    grid_pivot = report.grid.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"])
    assert by_timeout == grid_pivot
    assert by_timeout is not grid_pivot

    # 单列轴（low / protect）
    assert report.blocked_reason_pivot(["link.low_kb"]) == {"kill_timeout": {(500,): 5}}
    assert report.blocked_reason_pivot(["link.protect_low"]) == {"kill_timeout": {(True,): 5}}

    # 两轴 / 三轴（列按 axes 给定顺序 product）
    assert report.blocked_reason_pivot(["link.low_kb", "link.lmkd.kill_timeout_ms"]) == {
        "kill_timeout": {(500, 0): 0, (500, 1000): 2, (500, 2000): 3},
    }
    three = report.blocked_reason_pivot(
        ["link.low_kb", "link.protect_low", "link.lmkd.kill_timeout_ms"]
    )
    assert three == {
        "kill_timeout": {(500, True, 0): 0, (500, True, 1000): 2, (500, True, 2000): 3},
    }
    assert list(three["kill_timeout"].keys()) == [
        (500, True, 0),
        (500, True, 1000),
        (500, True, 2000),
    ]

    # 对账：各原因列合计 == report.blocked_reasons()[原因]["steps"]
    agg = report.blocked_reasons()
    assert list(agg.keys()) == ["kill_timeout"]
    assert agg["kill_timeout"]["steps"] == 5
    assert sum(by_timeout["kill_timeout"].values()) == 5
    assert sum(three["kill_timeout"].values()) == 5

    # 子报告 subset：列收窄为 (1000,)
    sub1000 = report.subset(lmkd_kill_timeout_ms=1000)
    assert len(sub1000) == 1
    assert sub1000.grid.axis_values["link.lmkd.kill_timeout_ms"] == (1000,)
    assert sub1000.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"]) == {
        "kill_timeout": {(1000,): 2}
    }
    # 子报告 subset 到 0 冷却（无阻断）→ {}
    sub0 = report.subset(lmkd_kill_timeout_ms=0)
    assert sub0.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"]) == {}

    # 子报告 slice_grid：多取值列 (0, 2000)
    sliced = report.slice_grid(lmkd_kill_timeout_ms=[0, 2000])
    assert len(sliced) == 2
    assert sliced.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"]) == {
        "kill_timeout": {(0,): 0, (2000,): 3}
    }

    # 原报告与网格不变
    assert report.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"]) == by_timeout
    assert [r.lmkd_blocked_reason_counts for r in report.rows] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]

    # 副本隔离
    snap = report.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"])
    by_timeout["kill_timeout"][(1000,)] = 99
    by_timeout["bogus"] = {}
    assert report.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"]) == snap
    assert report.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"]) is not snap

    # lmkd=None 基线报告（1 行）→ {}
    plain = _plain_report()
    assert len(plain) == 1
    assert plain.blocked_reason_pivot(["link.low_kb"]) == {}
    assert plain.grid.blocked_reason_pivot(["link.low_kb"]) == {}


# ---------------------------------------------------------------------------
# 走查 EO：校验与报错文案
# ---------------------------------------------------------------------------


def test_blocked_reason_pivot_validation():
    """走查 EO：axes 单个字符串 / bytes / 映射 / 空序列 / 空元组 / 本网格没有的轴 / 无法解析的轴 / 归一后重复。"""
    res = _cp_scan()
    baseline = res.blocked_reason_pivot([MIN_ADJ])

    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(MIN_ADJ)
    assert str(excinfo.value) == (
        f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 {MIN_ADJ!r}"
    )

    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(b"x")
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 b'x'"
    )

    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot({MIN_ADJ: 1})
    assert str(excinfo.value) == (
        f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能传映射 {{{MIN_ADJ!r}: 1}}"
    )

    for empty in ([], (), set()):
        with pytest.raises(ValueError) as excinfo:
            res.blocked_reason_pivot(empty)
        assert str(excinfo.value) == "blocked_reason_pivot 至少需要一个轴"

    # 本网格没有的（但语法合法的）轴
    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(["link.low_kb"])
    assert str(excinfo.value) == (
        "未知轴 'link.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）"
    )

    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot([MIN_ADJ, "group.bg.low_kb"])
    assert str(excinfo.value) == (
        "未知轴 'group.bg.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）"
    )

    # 无法解析的轴名：由 canonicalize（parse_global_axis）抛，不改写成「未知轴」
    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(["link.lmkd.nope"])
    assert str(excinfo.value) == (
        "未知的 LinkLmkdConfig 轴字段: link.lmkd.nope（支持 link.lmkd.min_adj、kill_timeout_ms 或 kill_heaviest）"
    )

    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(["lmkd.min_adj"])
    assert str(excinfo.value).startswith("无法识别的轴名 'lmkd.min_adj'（支持 ")

    # 归一后重复：报原始写法（第 2 个重复项）与轴总数
    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot([MIN_ADJ, MIN_ADJ])
    assert str(excinfo.value) == (
        f"blocked_reason_pivot 需要 2 个不同的轴（{MIN_ADJ!r} 重复）"
    )

    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot([MIN_ADJ, TIMEOUT, MIN_ADJ])
    assert str(excinfo.value) == (
        f"blocked_reason_pivot 需要 3 个不同的轴（{MIN_ADJ!r} 重复）"
    )

    # 报错不修改原结果
    assert res.blocked_reason_pivot([MIN_ADJ]) == baseline


# ---------------------------------------------------------------------------
# 走查 EP：模块级纯函数 pivot_blocked_reasons（假点对象）
# ---------------------------------------------------------------------------


def _fake_point(**params_and_counts):
    counts = params_and_counts.pop("__counts__", None)
    params = params_and_counts.pop("params")
    point = SimpleNamespace(params=params, lmkd_blocked_reason_counts=counts)
    return point


def test_pivot_blocked_reasons_pure_function():
    """走查 EP：假点 + canonicalize=str.upper + 默认 / 自定义 reason_counts、count<=0、稀疏点集补零、不可展开点跳过、空输入。"""
    axis_names = ("A", "B")
    axis_values = {"A": (1, 2), "B": (10, 20)}
    combos = [(1, 10), (1, 20), (2, 10), (2, 20)]

    pts = [
        _fake_point(params={"A": 1, "B": 10}, __counts__={}),
        _fake_point(params={"A": 1, "B": 20}, __counts__={"kv": 2}),
        _fake_point(params={"A": 2, "B": 10}, __counts__={"nv": 3}),
        _fake_point(params={"A": 2, "B": 20}, __counts__={"kv": 2, "nv": 1}),
    ]
    out = pivot_blocked_reasons(
        pts, axis_names, axis_values, ["a", "b"], canonicalize=str.upper
    )
    # axes 传小写 → canonicalize 归一为大写 A / B
    assert list(out.keys()) == ["kv", "nv"]
    assert out["kv"] == {(1, 10): 0, (1, 20): 2, (2, 10): 0, (2, 20): 2}
    assert out["nv"] == {(1, 10): 0, (1, 20): 0, (2, 10): 3, (2, 20): 1}
    for cells in out.values():
        assert list(cells.keys()) == combos

    # 自定义 reason_counts 回调：count <= 0 忽略；原因首次出现顺序跨点累计
    payload_pts = [
        SimpleNamespace(params={"A": 1, "B": 10}, payload={"x": 5, "zero": 0, "neg": -2}),
        SimpleNamespace(params={"A": 1, "B": 20}, payload={"x": 1, "y": 4}),
    ]
    custom = pivot_blocked_reasons(
        payload_pts,
        axis_names,
        axis_values,
        ["A"],
        canonicalize=str.upper,
        reason_counts=lambda p: p.payload,
    )
    assert list(custom.keys()) == ["x", "y"]
    assert list(custom["x"].keys()) == [(1,), (2,)]
    assert custom == {"x": {(1,): 6, (2,): 0}, "y": {(1,): 4, (2,): 0}}

    # 稀疏点集（非笛卡尔）：没点的列补 0；不在 axis_values 展开列里的点整点跳过（不产生原因行）
    sparse = [
        SimpleNamespace(params={"A": 1, "B": 10}, payload={"kv": 2}),
        SimpleNamespace(params={"A": 2, "B": 30}, payload={"kv": 5, "nv": 1}),
        SimpleNamespace(params={"A": 2, "B": 30}, payload={"ghost": 7}),
    ]
    sparse_out = pivot_blocked_reasons(
        sparse,
        axis_names,
        axis_values,
        ["a", "b"],
        canonicalize=str.upper,
        reason_counts=lambda p: p.payload,
    )
    assert sparse_out == {"kv": {(1, 10): 2, (1, 20): 0, (2, 10): 0, (2, 20): 0}}

    # 空点集 / 空生成器 → {}
    assert (
        pivot_blocked_reasons(
            [], axis_names, axis_values, ["A"], canonicalize=str.upper
        )
        == {}
    )
    empty_gen = pivot_blocked_reasons(
        (p for p in []), axis_names, axis_values, ["A"], canonicalize=str.upper
    )
    assert empty_gen == {}

    # 生成器 points 与列表结果一致（只遍历一遍）
    gen_out = pivot_blocked_reasons(
        (p for p in pts), axis_names, axis_values, ["A", "B"], canonicalize=str.upper
    )
    assert gen_out == out

    # 副本隔离：改返回值不影响下一次调用 / 入参
    out["kv"][(1, 20)] = 99
    out["nv"].clear()
    again = pivot_blocked_reasons(
        pts, axis_names, axis_values, ["a", "b"], canonicalize=str.upper
    )
    assert again == {
        "kv": {(1, 10): 0, (1, 20): 2, (2, 10): 0, (2, 20): 2},
        "nv": {(1, 10): 0, (1, 20): 0, (2, 10): 3, (2, 20): 1},
    }
    assert again is not out
    assert pts[1].lmkd_blocked_reason_counts == {"kv": 2}
