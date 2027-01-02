"""整机联动跨点视图的阻断原因透视多口径（knowledge/04 第 4.25 节，7.40）。

覆盖 `memcg_global_reason_pivot.pivot_blocked_reasons(..., metric=...)`、`PIVOT_METRICS`、
`MemcgGlobalWhatIfResult.blocked_reason_pivot(axes, *, metric)` / `export_blocked_reason_pivot(axes, *, metric, fmt, indent)`、
`MemcgGlobalCostBenefitReport` 同名方法，以及 `memcg_global_export` 的 `allow_float`：

- 走查 EW：what-if CP 2×2 网格（`min_adj [800, 850] × kill_timeout_ms [0, 1000]`）三种口径——`steps` 与 7.38 默认
  逐字段一致、`points` 被挡点数（该列出现过该原因的点数，每列每点最多计 1）、`share` 列内占比（round 6、零阻断列
  恒 0.0、非零列各原因占比之和 == 1.0）；单轴 / 两轴 / 轴序颠倒；`steps` / `points` 各自与 `blocked_reasons()` 对账；
  单元格类型（int / float）与副本隔离；
- 走查 EX：CM 单轴网格（`min_adj [750, 800, 850]`）及 `subset` / `slice_grid` 子网格的 `points` / `share`——列随子网格
  `axis_values` 收窄、只含子网格的点、原网格不变；
- 走查 EY：零阻断基线（CN bool 轴底座 `kill_heaviest [True, False]`、`lmkd=None` 1 点网格及各自子网格）三种口径的
  透视都 → `{}`、导出都 `"[]\\n"` / 只剩表头；
- 走查 EZ：代价-收益报告（DI 3 行 `low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`）的单 / 两 /
  三轴 `points` / `share`、与 `grid` 同口径、与 `report.blocked_reasons()` 对账、子报告 `subset` / `slice_grid` 收窄、
  `lmkd=None` 基线报告；
- 走查 FA：两层 `export_blocked_reason_pivot(..., metric=...)`——`points` 整数 JSON / CSV、`share` 浮点 JSON / CSV
  精确文本（`1.0` / `0.666667` / `0.333333` / `0.0`）、与 `json.dumps` 逐字一致、indent=None 紧凑、CSV 忽略 indent、
  轴序颠倒表头、默认 metric == `"steps"` 旧行为不变、空子网格、报告与 grid 一致、子报告导出；
- 走查 FB：口径校验与报错文字（`未知透视口径 ...`；口径先于 axes 校验；合法口径下 axes 报错沿用 7.38 文案；导出层
  `fmt` / `indent` 报错与优先级；口径错先于 `fmt`；报错不修改原结果）；
- 走查 FC：导出层 `allow_float` 纯函数——默认只收非负整数且旧文案逐字不变、`True` 放行非负 int / float（类型原样
  保留）、非法值（负数 / NaN / ±inf / bool / str / None）报 `透视表占比必须是非负数值...`、`allow_float` 非 bool 报
  `allow_float 必须是 bool...`、校验顺序（`pivot_records`：allow_float → axes → 结构；`export_pivot_json`：indent →
  records；`export_pivot_csv`：axes → records；`export_pivot`：fmt → 分派）、空表；
- 走查 FD：纯函数 `pivot_blocked_reasons`（`SimpleNamespace` 假点 + `canonicalize=str.upper`）：同列多点 `points` 计点
  不重计、`share` 列合计含同列全部点、count <= 0 忽略、稀疏非笛卡尔点集列补 0 / 0.0、空点集 / 全 0 次数、生成器
  points、自定义 `reason_counts` 回调、`PIVOT_METRICS` 常量、三种口径键序一致、副本隔离。

数值全部由 `memcg_global_reason_pivot.py` / `memcg_global_whatif.py` / `memcg_global_cost_benefit.py` 的确定性规则
给出（与 7.29 走查 CI / 7.30 走查 CN / 7.38 走查 EK ~ EP / 7.39 走查 EQ ~ EV 同底座）；断言只看列展开 / 补零 /
口径换算 / 合计对账 / 键序 / 导出文本 / 副本隔离等不变量，不依赖 pytest 以外任何库。
"""
import json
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
from sysperf.memcg_global_export import (
    export_pivot,
    export_pivot_csv,
    export_pivot_json,
    pivot_records,
)
from sysperf.memcg_global_reason_pivot import PIVOT_METRICS, pivot_blocked_reasons
from sysperf.memcg_global_whatif import run_memcg_global_grid

MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
HEAVIEST = "link.lmkd.kill_heaviest"
LOW = "link.low_kb"
PROTECT = "link.protect_low"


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
    """走查 CP / EK / EW 的 2×2 网格：min_adj [800, 850] × kill_timeout_ms [0, 1000]。"""
    return _run({MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]})


def _cm_scan():
    """走查 CM / EL / EX 的单轴网格：min_adj [750, 800, 850]（kill_timeout_ms 取底座 1000）。"""
    return _run({MIN_ADJ: [750, 800, 850]})


# ---------------------------------------------------------------------------
# CN 底座（7.30 走查 CN / 7.38 走查 EM）：三个 adj 900 的候选，体重 100 / 100 / 400，零阻断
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
# 代价-收益报告底座（7.35 走查 DI / 7.38 走查 EN / 7.39 走查 ET）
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
# 走查 EW：what-if CP 2×2 网格上的三种透视口径
# ---------------------------------------------------------------------------


def test_pivot_metrics_whatif_cp_grid():
    """走查 EW：CP 2×2 网格三种口径——steps == 7.38 默认、points 被挡点数、share 列内占比；单轴 / 两轴 / 轴序颠倒 / 对账。"""
    res = _cp_scan()
    assert len(res) == 4
    agg = res.blocked_reasons()
    assert list(agg.keys()) == ["kill_timeout", "no_victim"]
    assert {r: (e["steps"], e["points"]) for r, e in agg.items()} == {
        "kill_timeout": (4, 2),
        "no_victim": (4, 2),
    }

    # 默认口径 == metric="steps"（7.38 行为逐字段不变，且每次新对象）
    default = res.blocked_reason_pivot([MIN_ADJ, TIMEOUT])
    steps = res.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="steps")
    assert steps == default
    assert steps is not default
    assert steps == {
        "kill_timeout": {(800, 0): 0, (800, 1000): 2, (850, 0): 0, (850, 1000): 2},
        "no_victim": {(800, 0): 0, (800, 1000): 0, (850, 0): 3, (850, 1000): 1},
    }
    assert list(steps.keys()) == ["kill_timeout", "no_victim"]
    assert list(steps["kill_timeout"].keys()) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    for cells in steps.values():
        assert all(type(v) is int for v in cells.values())

    # points 口径：该列里出现过该原因（次数 > 0）的点数，每列每点最多计 1
    points = res.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="points")
    assert list(points.keys()) == ["kill_timeout", "no_victim"]
    assert list(points["no_victim"].keys()) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert points == {
        "kill_timeout": {(800, 0): 0, (800, 1000): 1, (850, 0): 0, (850, 1000): 1},
        "no_victim": {(800, 0): 0, (800, 1000): 0, (850, 0): 1, (850, 1000): 1},
    }
    for cells in points.values():
        assert all(type(v) is int for v in cells.values())

    # share 口径：列内占比 = 该原因该列次数 / 该列全部原因次数合计，round 6；零阻断列恒 0.0
    share = res.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share")
    assert list(share.keys()) == ["kill_timeout", "no_victim"]
    assert share == {
        "kill_timeout": {(800, 0): 0.0, (800, 1000): 1.0, (850, 0): 0.0, (850, 1000): 0.666667},
        "no_victim": {(800, 0): 0.0, (800, 1000): 0.0, (850, 0): 1.0, (850, 1000): 0.333333},
    }
    for cells in share.values():
        assert all(type(v) is float for v in cells.values())

    # 逐列手算对账：share == round(steps / 列合计, 6)；非零列占比之和 == 1.0，零阻断列全 0.0
    for col in [(800, 0), (800, 1000), (850, 0), (850, 1000)]:
        col_steps = sum(steps[r][col] for r in steps)
        for r in share:
            expected = round(steps[r][col] / col_steps, 6) if col_steps else 0.0
            assert share[r][col] == expected
        if col_steps:
            assert abs(sum(share[r][col] for r in share) - 1.0) <= 1e-6
        else:
            assert all(share[r][col] == 0.0 for r in share)
    assert sum(steps["kill_timeout"].values()) == agg["kill_timeout"]["steps"] == 4
    assert sum(steps["no_victim"].values()) == agg["no_victim"]["steps"] == 4
    assert sum(points["kill_timeout"].values()) == agg["kill_timeout"]["points"] == 2
    assert sum(points["no_victim"].values()) == agg["no_victim"]["points"] == 2

    # 单轴 min_adj：列合计 (800) 2 / (850) 6
    s_min = res.blocked_reason_pivot([MIN_ADJ], metric="share")
    assert s_min == {
        "kill_timeout": {(800,): 1.0, (850,): 0.333333},
        "no_victim": {(800,): 0.0, (850,): 0.666667},
    }
    p_min = res.blocked_reason_pivot([MIN_ADJ], metric="points")
    assert p_min == {
        "kill_timeout": {(800,): 1, (850,): 1},
        "no_victim": {(800,): 0, (850,): 2},
    }
    assert sum(p_min["no_victim"].values()) == agg["no_victim"]["points"] == 2

    # 单轴 timeout：列合计 (0) 3 / (1000) 5
    assert res.blocked_reason_pivot([TIMEOUT], metric="share") == {
        "kill_timeout": {(0,): 0.0, (1000,): 0.8},
        "no_victim": {(0,): 1.0, (1000,): 0.2},
    }
    assert res.blocked_reason_pivot([TIMEOUT], metric="points") == {
        "kill_timeout": {(0,): 0, (1000,): 2},
        "no_victim": {(0,): 1, (1000,): 1},
    }

    # 轴序颠倒：列序随 axes 变，口径数值不变
    assert res.blocked_reason_pivot([TIMEOUT, MIN_ADJ], metric="share") == {
        "kill_timeout": {(0, 800): 0.0, (0, 850): 0.0, (1000, 800): 1.0, (1000, 850): 0.666667},
        "no_victim": {(0, 800): 0.0, (0, 850): 1.0, (1000, 800): 0.0, (1000, 850): 0.333333},
    }
    assert res.blocked_reason_pivot([TIMEOUT, MIN_ADJ], metric="points") == {
        "kill_timeout": {(0, 800): 0, (0, 850): 0, (1000, 800): 1, (1000, 850): 1},
        "no_victim": {(0, 800): 0, (0, 850): 1, (1000, 800): 0, (1000, 850): 1},
    }

    # 副本隔离：改返回值不影响下一次调用 / points 明细
    snap_s = res.blocked_reason_pivot([MIN_ADJ], metric="share")
    snap_p = res.blocked_reason_pivot([MIN_ADJ], metric="points")
    s_min["kill_timeout"][(800,)] = 9.0
    s_min["no_victim"].clear()
    p_min["kill_timeout"][(800,)] = 99
    assert res.blocked_reason_pivot([MIN_ADJ], metric="share") == snap_s
    assert res.blocked_reason_pivot([MIN_ADJ], metric="share") is not snap_s
    assert res.blocked_reason_pivot([MIN_ADJ], metric="points") == snap_p
    assert res.points[1].lmkd_blocked_reason_counts == {"kill_timeout": 2}
    assert res.points[3].lmkd_blocked_reason_counts == {"kill_timeout": 2, "no_victim": 1}


# ---------------------------------------------------------------------------
# 走查 EX：CM 单轴网格与子网格（subset / slice_grid）上的 points / share
# ---------------------------------------------------------------------------


def test_pivot_metrics_min_adj_subgrid():
    """走查 EX：CM 单轴网格（min_adj 3 档）与子网格的 points / share——列随子网格收窄、只含子网格的点。"""
    res = _cm_scan()
    assert len(res) == 3
    agg = res.blocked_reasons()
    assert {r: (e["steps"], e["points"]) for r, e in agg.items()} == {
        "kill_timeout": (6, 3),
        "no_victim": (1, 1),
    }
    steps = res.blocked_reason_pivot([MIN_ADJ], metric="steps")
    points = res.blocked_reason_pivot([MIN_ADJ], metric="points")
    share = res.blocked_reason_pivot([MIN_ADJ], metric="share")
    assert steps == {
        "kill_timeout": {(750,): 2, (800,): 2, (850,): 2},
        "no_victim": {(750,): 0, (800,): 0, (850,): 1},
    }
    assert points == {
        "kill_timeout": {(750,): 1, (800,): 1, (850,): 1},
        "no_victim": {(750,): 0, (800,): 0, (850,): 1},
    }
    assert share == {
        "kill_timeout": {(750,): 1.0, (800,): 1.0, (850,): 0.666667},
        "no_victim": {(750,): 0.0, (800,): 0.0, (850,): 0.333333},
    }
    for reason in ("kill_timeout", "no_victim"):
        assert sum(steps[reason].values()) == agg[reason]["steps"]
        assert sum(points[reason].values()) == agg[reason]["points"]
    for col in [(750,), (800,), (850,)]:
        assert abs(sum(share[r][col] for r in share) - 1.0) <= 1e-6

    # 子网格 subset(min_adj=850)：列收窄成 (850,)
    sub850 = res.subset({MIN_ADJ: 850})
    assert sub850.axis_values == {MIN_ADJ: (850,)}
    assert sub850.blocked_reason_pivot([MIN_ADJ], metric="points") == {
        "kill_timeout": {(850,): 1},
        "no_victim": {(850,): 1},
    }
    assert sub850.blocked_reason_pivot([MIN_ADJ], metric="share") == {
        "kill_timeout": {(850,): 0.666667},
        "no_victim": {(850,): 0.333333},
    }

    # 切片 slice_grid([750, 850])：800 列消失，只含两列
    sliced = res.slice_grid({MIN_ADJ: [750, 850]})
    assert sliced.blocked_reason_pivot([MIN_ADJ], metric="points") == {
        "kill_timeout": {(750,): 1, (850,): 1},
        "no_victim": {(750,): 0, (850,): 1},
    }
    assert sliced.blocked_reason_pivot([MIN_ADJ], metric="share") == {
        "kill_timeout": {(750,): 1.0, (850,): 0.666667},
        "no_victim": {(750,): 0.0, (850,): 0.333333},
    }

    # 切片到 750 一档：只含该档真实出现过的原因
    low_only = res.slice_grid({MIN_ADJ: [750]})
    assert low_only.blocked_reason_pivot([MIN_ADJ], metric="points") == {
        "kill_timeout": {(750,): 1}
    }
    assert low_only.blocked_reason_pivot([MIN_ADJ], metric="share") == {
        "kill_timeout": {(750,): 1.0}
    }

    # 原网格不变
    assert res.blocked_reason_pivot([MIN_ADJ], metric="points") == points
    assert res.blocked_reason_pivot([MIN_ADJ], metric="share") == share


# ---------------------------------------------------------------------------
# 走查 EY：零阻断基线（CN 底座 / lmkd=None / 子网格）
# ---------------------------------------------------------------------------


def test_pivot_metrics_zero_baseline():
    """走查 EY：CN bool 轴底座、lmkd=None 1 点网格及子网格，三种口径透视都 → {}、导出都退化空表。"""
    cn = _cn_scan()
    assert len(cn) == 2
    assert cn.blocked_reasons() == {}
    sub_heavy = cn.subset({HEAVIEST: True})
    assert len(sub_heavy) == 1
    for metric in PIVOT_METRICS:
        first = cn.blocked_reason_pivot([HEAVIEST], metric=metric)
        assert first == {}
        assert cn.blocked_reason_pivot([HEAVIEST], metric=metric) is not first
        assert sub_heavy.blocked_reason_pivot([HEAVIEST], metric=metric) == {}
        assert cn.export_blocked_reason_pivot([HEAVIEST], metric=metric) == "[]\n"
        assert cn.export_blocked_reason_pivot([HEAVIEST], metric=metric, indent=None) == "[]\n"
        assert cn.export_blocked_reason_pivot([HEAVIEST], metric=metric, fmt="csv") == (
            "reason,link.lmkd.kill_heaviest,count\n"
        )

    plain = _run({"link.low_kb": [500]}, link=GlobalLinkConfig(min_kb=200, low_kb=500))
    assert len(plain) == 1
    for metric in PIVOT_METRICS:
        pv = plain.blocked_reason_pivot(["link.low_kb"], metric=metric)
        assert pv == {}
        assert plain.blocked_reason_pivot(["link.low_kb"], metric=metric) is not pv
        assert plain.export_blocked_reason_pivot(["link.low_kb"], metric=metric) == "[]\n"
        assert plain.export_blocked_reason_pivot(["link.low_kb"], metric=metric, fmt="csv") == (
            "reason,link.low_kb,count\n"
        )


# ---------------------------------------------------------------------------
# 走查 EZ：代价-收益报告侧的三种透视口径
# ---------------------------------------------------------------------------


def test_pivot_metrics_cost_benefit_report():
    """走查 EZ：DI 3 行报告的单 / 两 / 三轴 points / share、与 grid 一致、与 blocked_reasons 对账、子报告收窄。"""
    report = _ct_report()
    assert len(report) == 3
    assert report.axis_names == (LOW, PROTECT, TIMEOUT)
    agg = report.blocked_reasons()
    assert agg == report.grid.blocked_reasons()
    assert list(agg.keys()) == ["kill_timeout"]
    assert (agg["kill_timeout"]["steps"], agg["kill_timeout"]["points"]) == (5, 2)

    # 默认口径 == steps（旧行为不变）
    assert report.blocked_reason_pivot([TIMEOUT]) == report.blocked_reason_pivot(
        [TIMEOUT], metric="steps"
    )
    assert report.blocked_reason_pivot([TIMEOUT], metric="steps") == {
        "kill_timeout": {(0,): 0, (1000,): 2, (2000,): 3}
    }

    # 单轴 kill_timeout_ms：points / share
    by_timeout = report.blocked_reason_pivot([TIMEOUT], metric="points")
    assert list(by_timeout.keys()) == ["kill_timeout"]
    assert by_timeout == {"kill_timeout": {(0,): 0, (1000,): 1, (2000,): 1}}
    assert by_timeout == report.grid.blocked_reason_pivot([TIMEOUT], metric="points")
    assert by_timeout is not report.grid.blocked_reason_pivot([TIMEOUT], metric="points")
    by_timeout_share = report.blocked_reason_pivot([TIMEOUT], metric="share")
    assert by_timeout_share == {"kill_timeout": {(0,): 0.0, (1000,): 1.0, (2000,): 1.0}}
    assert by_timeout_share == report.grid.blocked_reason_pivot([TIMEOUT], metric="share")

    # 单列轴 low / protect：整列只有 kill_timeout 一个原因 → share 恒 1.0，points == 2（该原因出现在两行）
    assert report.blocked_reason_pivot([LOW], metric="points") == {"kill_timeout": {(500,): 2}}
    assert report.blocked_reason_pivot([LOW], metric="share") == {"kill_timeout": {(500,): 1.0}}
    assert report.blocked_reason_pivot([PROTECT], metric="points") == {"kill_timeout": {(True,): 2}}
    assert report.blocked_reason_pivot([PROTECT], metric="share") == {"kill_timeout": {(True,): 1.0}}

    # 两轴 / 三轴
    assert report.blocked_reason_pivot([LOW, TIMEOUT], metric="points") == {
        "kill_timeout": {(500, 0): 0, (500, 1000): 1, (500, 2000): 1},
    }
    assert report.blocked_reason_pivot([LOW, TIMEOUT], metric="share") == {
        "kill_timeout": {(500, 0): 0.0, (500, 1000): 1.0, (500, 2000): 1.0},
    }
    three_p = report.blocked_reason_pivot([LOW, PROTECT, TIMEOUT], metric="points")
    assert three_p == {
        "kill_timeout": {(500, True, 0): 0, (500, True, 1000): 1, (500, True, 2000): 1}
    }
    assert list(three_p["kill_timeout"].keys()) == [
        (500, True, 0),
        (500, True, 1000),
        (500, True, 2000),
    ]
    assert report.blocked_reason_pivot([LOW, PROTECT, TIMEOUT], metric="share") == {
        "kill_timeout": {(500, True, 0): 0.0, (500, True, 1000): 1.0, (500, True, 2000): 1.0}
    }

    # 对账：steps / points 口径各列之和 == blocked_reasons()[原因][同名字段]
    for metric in ("steps", "points"):
        table = report.blocked_reason_pivot([TIMEOUT], metric=metric)
        assert sum(table["kill_timeout"].values()) == agg["kill_timeout"][metric]

    # 子报告 subset / slice_grid：列随子网格收窄
    sub1000 = report.subset(lmkd_kill_timeout_ms=1000)
    assert len(sub1000) == 1
    assert sub1000.blocked_reason_pivot([TIMEOUT], metric="points") == {
        "kill_timeout": {(1000,): 1}
    }
    assert sub1000.blocked_reason_pivot([TIMEOUT], metric="share") == {
        "kill_timeout": {(1000,): 1.0}
    }
    sub0 = report.subset(lmkd_kill_timeout_ms=0)
    assert sub0.blocked_reason_pivot([TIMEOUT], metric="points") == {}
    assert sub0.blocked_reason_pivot([TIMEOUT], metric="share") == {}
    sliced = report.slice_grid(lmkd_kill_timeout_ms=[0, 2000])
    assert sliced.blocked_reason_pivot([TIMEOUT], metric="points") == {
        "kill_timeout": {(0,): 0, (2000,): 1}
    }
    assert sliced.blocked_reason_pivot([TIMEOUT], metric="share") == {
        "kill_timeout": {(0,): 0.0, (2000,): 1.0}
    }

    # 原报告 / 网格不变 + 副本隔离
    snap_share = report.blocked_reason_pivot([TIMEOUT], metric="share")
    by_timeout["kill_timeout"][(0,)] = 99
    by_timeout["bogus"] = {}
    by_timeout_share["kill_timeout"][(0,)] = 9.0
    assert report.blocked_reason_pivot([TIMEOUT], metric="points") == {
        "kill_timeout": {(0,): 0, (1000,): 1, (2000,): 1}
    }
    assert report.blocked_reason_pivot([TIMEOUT], metric="share") == snap_share
    assert report.blocked_reason_pivot([TIMEOUT], metric="share") is not snap_share
    assert [r.lmkd_blocked_reason_counts for r in report.rows] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]

    # lmkd=None 基线报告
    plain = _plain_report()
    assert len(plain) == 1
    for metric in PIVOT_METRICS:
        assert plain.blocked_reason_pivot(["link.low_kb"], metric=metric) == {}
        assert plain.grid.blocked_reason_pivot(["link.low_kb"], metric=metric) == {}
        assert plain.export_blocked_reason_pivot(["link.low_kb"], metric=metric) == "[]\n"


# ---------------------------------------------------------------------------
# 走查 FA：两层 export_blocked_reason_pivot(..., metric=...) 的精确文本
# ---------------------------------------------------------------------------


def test_pivot_export_metrics_whatif_and_report():
    """走查 FA：points 整数 / share 浮点的 JSON / CSV 精确文本、indent 变体、CSV 忽略 indent、空子网格、报告与 grid 一致。"""
    res = _cp_scan()

    # points 两轴 JSON：整数 count，与 json.dumps 逐字一致
    expected_points = [
        {"reason": "kill_timeout", MIN_ADJ: 800, TIMEOUT: 0, "count": 0},
        {"reason": "kill_timeout", MIN_ADJ: 800, TIMEOUT: 1000, "count": 1},
        {"reason": "kill_timeout", MIN_ADJ: 850, TIMEOUT: 0, "count": 0},
        {"reason": "kill_timeout", MIN_ADJ: 850, TIMEOUT: 1000, "count": 1},
        {"reason": "no_victim", MIN_ADJ: 800, TIMEOUT: 0, "count": 0},
        {"reason": "no_victim", MIN_ADJ: 800, TIMEOUT: 1000, "count": 0},
        {"reason": "no_victim", MIN_ADJ: 850, TIMEOUT: 0, "count": 1},
        {"reason": "no_victim", MIN_ADJ: 850, TIMEOUT: 1000, "count": 1},
    ]
    points_json = res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="points")
    assert points_json == json.dumps(expected_points, ensure_ascii=False, indent=2) + "\n"
    loaded_points = json.loads(points_json)
    assert loaded_points == expected_points
    assert all(type(r["count"]) is int for r in loaded_points)
    assert [list(r.keys()) for r in loaded_points] == [
        ["reason", MIN_ADJ, TIMEOUT, "count"]
    ] * 8

    # share 两轴 JSON：浮点 count（0.0 / 1.0 / 0.666667 / 0.333333），indent=None 紧凑单行
    expected_share = [
        {"reason": "kill_timeout", MIN_ADJ: 800, TIMEOUT: 0, "count": 0.0},
        {"reason": "kill_timeout", MIN_ADJ: 800, TIMEOUT: 1000, "count": 1.0},
        {"reason": "kill_timeout", MIN_ADJ: 850, TIMEOUT: 0, "count": 0.0},
        {"reason": "kill_timeout", MIN_ADJ: 850, TIMEOUT: 1000, "count": 0.666667},
        {"reason": "no_victim", MIN_ADJ: 800, TIMEOUT: 0, "count": 0.0},
        {"reason": "no_victim", MIN_ADJ: 800, TIMEOUT: 1000, "count": 0.0},
        {"reason": "no_victim", MIN_ADJ: 850, TIMEOUT: 0, "count": 1.0},
        {"reason": "no_victim", MIN_ADJ: 850, TIMEOUT: 1000, "count": 0.333333},
    ]
    share_json = res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share")
    assert share_json == json.dumps(expected_share, ensure_ascii=False, indent=2) + "\n"
    loaded_share = json.loads(share_json)
    assert loaded_share == expected_share
    assert all(type(r["count"]) is float for r in loaded_share)
    assert res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share", indent=None) == (
        json.dumps(expected_share, ensure_ascii=False, indent=None) + "\n"
    )
    assert res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share", indent=0) == (
        json.dumps(expected_share, ensure_ascii=False, indent=0) + "\n"
    )
    assert json.loads(
        res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share", indent=4)
    ) == expected_share

    # points 单轴 CSV（整数）
    assert res.export_blocked_reason_pivot([MIN_ADJ], metric="points", fmt="csv") == (
        "reason,link.lmkd.min_adj,count\n"
        "kill_timeout,800,1\n"
        "kill_timeout,850,1\n"
        "no_victim,800,0\n"
        "no_victim,850,2\n"
    )
    # share 单轴 CSV（占比经 encode_cell → str(float)：1.0 / 0.333333 / 0.0 / 0.666667）
    assert res.export_blocked_reason_pivot([MIN_ADJ], metric="share", fmt="csv") == (
        "reason,link.lmkd.min_adj,count\n"
        "kill_timeout,800,1.0\n"
        "kill_timeout,850,0.333333\n"
        "no_victim,800,0.0\n"
        "no_victim,850,0.666667\n"
    )
    # CSV 忽略 indent（含 share 浮点口径）
    assert res.export_blocked_reason_pivot([MIN_ADJ], metric="share", fmt="csv", indent=-1) == (
        res.export_blocked_reason_pivot([MIN_ADJ], metric="share", fmt="csv")
    )
    # 轴序颠倒 share CSV：表头列序随 axes 顺序
    assert res.export_blocked_reason_pivot([TIMEOUT, MIN_ADJ], metric="share", fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,link.lmkd.min_adj,count\n"
        "kill_timeout,0,800,0.0\n"
        "kill_timeout,0,850,0.0\n"
        "kill_timeout,1000,800,1.0\n"
        "kill_timeout,1000,850,0.666667\n"
        "no_victim,0,800,0.0\n"
        "no_victim,0,850,1.0\n"
        "no_victim,1000,800,0.0\n"
        "no_victim,1000,850,0.333333\n"
    )

    # 默认 metric 与 metric="steps" 逐字一致（7.39 旧行为不变）
    default_json = res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT])
    assert res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="steps") == default_json
    assert res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], fmt="csv") == (
        res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="steps", fmt="csv")
    )

    # 零阻断子网格（(800, 0) 1 点，无阻断）：三种口径导出都退化为空表
    zero = res.subset({MIN_ADJ: 800, TIMEOUT: 0})
    assert len(zero) == 1
    assert zero.blocked_reasons() == {}
    for metric in PIVOT_METRICS:
        assert zero.export_blocked_reason_pivot([MIN_ADJ], metric=metric) == "[]\n"
        assert zero.export_blocked_reason_pivot([MIN_ADJ], metric=metric, fmt="csv") == (
            "reason,link.lmkd.min_adj,count\n"
        )

    # 代价-收益报告侧：points / share 导出与 grid 逐字一致
    report = _ct_report()
    expected_report_points = [
        {"reason": "kill_timeout", TIMEOUT: 0, "count": 0},
        {"reason": "kill_timeout", TIMEOUT: 1000, "count": 1},
        {"reason": "kill_timeout", TIMEOUT: 2000, "count": 1},
    ]
    assert report.export_blocked_reason_pivot([TIMEOUT], metric="points") == (
        json.dumps(expected_report_points, ensure_ascii=False, indent=2) + "\n"
    )
    assert report.export_blocked_reason_pivot([TIMEOUT], metric="points") == (
        report.grid.export_blocked_reason_pivot([TIMEOUT], metric="points")
    )
    assert report.export_blocked_reason_pivot([TIMEOUT], metric="points", fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,0,0\n"
        "kill_timeout,1000,1\n"
        "kill_timeout,2000,1\n"
    )
    assert report.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,0,0.0\n"
        "kill_timeout,1000,1.0\n"
        "kill_timeout,2000,1.0\n"
    )
    assert report.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT], metric="share", fmt="csv") == (
        "reason,link.low_kb,link.protect_low,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,500,true,0,0.0\n"
        "kill_timeout,500,true,1000,1.0\n"
        "kill_timeout,500,true,2000,1.0\n"
    )
    assert report.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT], metric="share") == (
        report.grid.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT], metric="share")
    )

    # 子报告 subset / slice_grid 导出
    sub1000 = report.subset(lmkd_kill_timeout_ms=1000)
    assert sub1000.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,1000,1.0\n"
    )
    assert sub1000.export_blocked_reason_pivot([TIMEOUT], metric="points") == (
        json.dumps([{"reason": "kill_timeout", TIMEOUT: 1000, "count": 1}], ensure_ascii=False, indent=2)
        + "\n"
    )
    sliced = report.slice_grid(lmkd_kill_timeout_ms=[0, 2000])
    assert sliced.export_blocked_reason_pivot([TIMEOUT], metric="points", fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,0,0\n"
        "kill_timeout,2000,1\n"
    )
    assert sliced.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,0,0.0\n"
        "kill_timeout,2000,1.0\n"
    )
    sub0 = report.subset(lmkd_kill_timeout_ms=0)
    for metric in PIVOT_METRICS:
        assert sub0.export_blocked_reason_pivot([TIMEOUT], metric=metric) == "[]\n"
        assert sub0.export_blocked_reason_pivot([TIMEOUT], metric=metric, fmt="csv") == (
            "reason,link.lmkd.kill_timeout_ms,count\n"
        )


# ---------------------------------------------------------------------------
# 走查 FB：口径校验与报错文案 / 优先级
# ---------------------------------------------------------------------------


def test_pivot_metric_validation():
    """走查 FB：未知口径报错、口径先于 axes、合法口径沿用 7.38 axes 文案、导出 fmt / indent 优先级、报错不改原结果。"""
    res = _cp_scan()
    baseline_share = res.blocked_reason_pivot([MIN_ADJ], metric="share")
    baseline_export = res.export_blocked_reason_pivot([MIN_ADJ], metric="share", fmt="csv")

    for bad in ("bogus", "SHARE", "step", "", None, True, 1, ["steps"]):
        expected = f"未知透视口径 {bad!r}（可选: 'steps', 'points', 'share'）"
        with pytest.raises(ValueError) as excinfo:
            res.blocked_reason_pivot([MIN_ADJ], metric=bad)
        assert str(excinfo.value) == expected
        with pytest.raises(ValueError) as excinfo:
            res.export_blocked_reason_pivot([MIN_ADJ], metric=bad)
        assert str(excinfo.value) == expected

    report = _ct_report()
    with pytest.raises(ValueError) as excinfo:
        report.blocked_reason_pivot([TIMEOUT], metric="median")
    assert str(excinfo.value) == "未知透视口径 'median'（可选: 'steps', 'points', 'share'）"
    with pytest.raises(ValueError) as excinfo:
        report.export_blocked_reason_pivot([TIMEOUT], metric="median", fmt="csv")
    assert str(excinfo.value) == "未知透视口径 'median'（可选: 'steps', 'points', 'share'）"

    # 口径先于 axes 校验：axes 与 metric 同时非法时报口径错
    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(MIN_ADJ, metric="bogus")
    assert str(excinfo.value) == "未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）"
    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(["link.lmkd.nope"], metric="bogus")
    assert str(excinfo.value) == "未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）"
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot(MIN_ADJ, metric="bogus")
    assert str(excinfo.value) == "未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）"

    # 合法口径下 axes 报错沿用 7.38 文案
    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(MIN_ADJ, metric="share")
    assert str(excinfo.value) == (
        f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 {MIN_ADJ!r}"
    )
    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(["link.low_kb"], metric="points")
    assert str(excinfo.value) == (
        "未知轴 'link.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）"
    )
    with pytest.raises(ValueError) as excinfo:
        res.blocked_reason_pivot(["link.lmkd.nope"], metric="points")
    assert str(excinfo.value) == (
        "未知的 LinkLmkdConfig 轴字段: link.lmkd.nope（支持 link.lmkd.min_adj、kill_timeout_ms 或 kill_heaviest）"
    )
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ, MIN_ADJ], metric="share")
    assert str(excinfo.value) == (
        f"blocked_reason_pivot 需要 2 个不同的轴（{MIN_ADJ!r} 重复）"
    )

    # 导出层 fmt / indent 报错文案与优先级（先用合法口径取表，再走导出校验）
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], metric="share", fmt="xml")
    assert str(excinfo.value) == "未知导出格式 'xml'（可选: 'json', 'csv'）"
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], metric="share", indent=-1)
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 -1"
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], metric="share", indent=True)
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 True"
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], fmt="xml")
    assert str(excinfo.value) == "未知导出格式 'xml'（可选: 'json', 'csv'）"
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], metric="points", indent=-1, fmt="json")
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 -1"
    # 口径非法时先于 fmt 报错（先取表再导出）
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], metric="bogus", fmt="xml")
    assert str(excinfo.value) == "未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）"
    # 报告侧 fmt / indent 报错同 7.39
    with pytest.raises(ValueError) as excinfo:
        report.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="tsv")
    assert str(excinfo.value) == "未知导出格式 'tsv'（可选: 'json', 'csv'）"
    with pytest.raises(ValueError) as excinfo:
        report.export_blocked_reason_pivot([TIMEOUT], metric="points", indent="2")
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 '2'"

    # 报错不修改原结果
    assert res.blocked_reason_pivot([MIN_ADJ], metric="share") == baseline_share
    assert res.export_blocked_reason_pivot([MIN_ADJ], metric="share", fmt="csv") == baseline_export
    assert res.export_blocked_reason_pivot([MIN_ADJ]) == res.export_blocked_reason_pivot(
        [MIN_ADJ], metric="steps"
    )


# ---------------------------------------------------------------------------
# 走查 FC：导出层 allow_float 纯函数（默认旧行为不变 / True 放行非负数值 / 校验顺序）
# ---------------------------------------------------------------------------


def test_pivot_export_allow_float_pure():
    """走查 FC：allow_float 默认仍只收非负整数（旧文案逐字不变）、True 放行非负 int / float、非法值 / 非法开关 / 校验顺序。"""
    # 默认 allow_float=False：7.39 旧行为逐字不变（1.0 / 0.5 仍按非整数报错）
    for bad_count in (-1, True, False, 1.0, 0.5, "3", None, float("nan")):
        with pytest.raises(ValueError) as excinfo:
            pivot_records(["a"], {"r": {(1,): bad_count}})
        assert str(excinfo.value) == f"透视表计数必须是非负整数，得到 {bad_count!r}"
        with pytest.raises(ValueError) as excinfo:
            pivot_records(["a"], {"r": {(1,): bad_count}}, allow_float=False)
        assert str(excinfo.value) == f"透视表计数必须是非负整数，得到 {bad_count!r}"

    # allow_float=True：放行非负 int / float，且记录里保留原类型
    assert pivot_records(["k"], {"r": {(1,): 0.5}}, allow_float=True) == [
        {"reason": "r", "k": 1, "count": 0.5}
    ]
    assert pivot_records(["k"], {"r": {(1,): 0.0}}, allow_float=True) == [
        {"reason": "r", "k": 1, "count": 0.0}
    ]
    assert pivot_records(["k"], {"r": {(1,): 1.0}}, allow_float=True) == [
        {"reason": "r", "k": 1, "count": 1.0}
    ]
    assert pivot_records(["k"], {"r": {(1,): 2}}, allow_float=True) == [
        {"reason": "r", "k": 1, "count": 2}
    ]
    rec_f = pivot_records(["k"], {"r": {(1,): 1.0}}, allow_float=True)[0]
    assert type(rec_f["count"]) is float
    rec_i = pivot_records(["k"], {"r": {(1,): 1}}, allow_float=True)[0]
    assert type(rec_i["count"]) is int

    # JSON / CSV / export_pivot 透传 allow_float
    assert export_pivot_json(["k"], {"r": {(1,): 1.0}}, allow_float=True) == (
        '[\n  {\n    "reason": "r",\n    "k": 1,\n    "count": 1.0\n  }\n]\n'
    )
    assert export_pivot_json(["k"], {"r": {(1,): 0.666667}}, indent=None, allow_float=True) == (
        '[{"reason": "r", "k": 1, "count": 0.666667}]\n'
    )
    assert export_pivot_csv(["k"], {"r": {(1,): 0.666667}}, allow_float=True) == (
        "reason,k,count\nr,1,0.666667\n"
    )
    assert export_pivot_csv(["k"], {"r": {(1,): 0.0}}, allow_float=True) == "reason,k,count\nr,1,0.0\n"
    assert export_pivot_csv(["k"], {"r": {(1,): 1.0}}, allow_float=True) == "reason,k,count\nr,1,1.0\n"
    assert export_pivot(["k"], {"r": {(1,): 0.25}}, fmt="csv", allow_float=True) == (
        "reason,k,count\nr,1,0.25\n"
    )
    assert export_pivot(["k"], {"r": {(1,): 0.25}}, fmt="json", indent=None, allow_float=True) == (
        '[{"reason": "r", "k": 1, "count": 0.25}]\n'
    )
    assert export_pivot_csv((a for a in ["k"]), {"r": {(1,): 0.5}}, allow_float=True) == (
        "reason,k,count\nr,1,0.5\n"
    )

    # 空表在 allow_float=True 下同样空
    assert export_pivot_json(["k"], {}, allow_float=True) == "[]\n"
    assert export_pivot_csv(["k"], {}, allow_float=True) == "reason,k,count\n"
    assert export_pivot(["k"], {}, allow_float=True) == "[]\n"
    assert export_pivot(["k"], {}, fmt="csv", allow_float=True) == "reason,k,count\n"

    # allow_float=True 的非法单元格取值（负数 / NaN / ±inf / bool / str / None）
    for bad in (-0.001, -1, float("nan"), float("inf"), float("-inf"), True, False, "0.5", None):
        with pytest.raises(ValueError) as excinfo:
            pivot_records(["k"], {"r": {(1,): bad}}, allow_float=True)
        assert str(excinfo.value) == f"透视表占比必须是非负数值，得到 {bad!r}"

    # allow_float 必须是 bool
    for bad_flag in ("yes", 1, 0, None, [], {}):
        with pytest.raises(ValueError) as excinfo:
            pivot_records(["k"], {}, allow_float=bad_flag)
        assert str(excinfo.value) == f"allow_float 必须是 bool，得到 {bad_flag!r}"
    for bad_flag in ("yes", 1, None):
        expected = f"allow_float 必须是 bool，得到 {bad_flag!r}"
        with pytest.raises(ValueError) as excinfo:
            export_pivot_json(["k"], {}, allow_float=bad_flag)
        assert str(excinfo.value) == expected
        with pytest.raises(ValueError) as excinfo:
            export_pivot_csv(["k"], {}, allow_float=bad_flag)
        assert str(excinfo.value) == expected
        with pytest.raises(ValueError) as excinfo:
            export_pivot(["k"], {}, allow_float=bad_flag)
        assert str(excinfo.value) == expected

    # 校验顺序：pivot_records 先 allow_float → axes → 结构 / 单元格
    with pytest.raises(ValueError) as excinfo:
        pivot_records("bad-axes", "bad-pivot", allow_float="x")
    assert str(excinfo.value) == "allow_float 必须是 bool，得到 'x'"
    with pytest.raises(ValueError) as excinfo:
        pivot_records("bad-axes", {}, allow_float=True)
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 'bad-axes'"
    )
    with pytest.raises(ValueError) as excinfo:
        pivot_records(["k"], "not-mapping", allow_float=True)
    assert str(excinfo.value) == "透视表必须是 原因 → {列: 计数} 映射，得到 str"
    # 结构错误（列键非元组 / 长度不符）在 allow_float=True 下仍按旧文案
    with pytest.raises(ValueError) as excinfo:
        pivot_records(["k"], {"r": {"x": 0.5}}, allow_float=True)
    assert str(excinfo.value) == "透视表列键必须是元组（如 (800,) / (800, 0)），得到 'x'"
    with pytest.raises(ValueError) as excinfo:
        pivot_records(["k"], {"r": {(1, 2): 0.5}}, allow_float=True)
    assert str(excinfo.value) == "透视表列键 (1, 2) 的长度 2 与轴数 1 不符（需要 1 个轴）"
    # json：indent 先于 allow_float；export_pivot：fmt 先于 allow_float；csv：axes 先于 allow_float
    with pytest.raises(ValueError) as excinfo:
        export_pivot_json(["k"], {}, indent=-1, allow_float="x")
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 -1"
    with pytest.raises(ValueError) as excinfo:
        export_pivot(["k"], {}, fmt="xml", allow_float="x")
    assert str(excinfo.value) == "未知导出格式 'xml'（可选: 'json', 'csv'）"
    with pytest.raises(ValueError) as excinfo:
        export_pivot_csv("bad-axes", {}, allow_float="x")
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 'bad-axes'"
    )


# ---------------------------------------------------------------------------
# 走查 FD：模块级纯函数 pivot_blocked_reasons 的三种口径（假点对象）
# ---------------------------------------------------------------------------


def test_pivot_blocked_reasons_metric_pure_function():
    """走查 FD：假点 + canonicalize=str.upper 下的 steps / points / share——同列多点、count<=0、稀疏列、空输入、生成器、回调。"""
    assert PIVOT_METRICS == ("steps", "points", "share")
    axis_names = ("A", "B")
    axis_values = {"A": (1, 2), "B": (10, 20)}
    combos = [(1, 10), (1, 20), (2, 10), (2, 20)]
    pts = [
        SimpleNamespace(params={"A": 1, "B": 10}, lmkd_blocked_reason_counts={}),
        SimpleNamespace(params={"A": 1, "B": 20}, lmkd_blocked_reason_counts={"kv": 2}),
        SimpleNamespace(params={"A": 2, "B": 10}, lmkd_blocked_reason_counts={"nv": 3}),
        SimpleNamespace(params={"A": 2, "B": 20}, lmkd_blocked_reason_counts={"kv": 2, "nv": 1}),
    ]

    def pivot(metric, axes=("a", "b")):
        return pivot_blocked_reasons(
            pts,
            axis_names,
            axis_values,
            list(axes),
            canonicalize=str.upper,
            metric=metric,
        )

    steps = pivot("steps")
    assert steps == pivot_blocked_reasons(
        pts, axis_names, axis_values, ["a", "b"], canonicalize=str.upper
    )
    assert steps == {
        "kv": {(1, 10): 0, (1, 20): 2, (2, 10): 0, (2, 20): 2},
        "nv": {(1, 10): 0, (1, 20): 0, (2, 10): 3, (2, 20): 1},
    }
    points = pivot("points")
    assert list(points.keys()) == ["kv", "nv"]
    assert points == {
        "kv": {(1, 10): 0, (1, 20): 1, (2, 10): 0, (2, 20): 1},
        "nv": {(1, 10): 0, (1, 20): 0, (2, 10): 1, (2, 20): 1},
    }
    share = pivot("share")
    assert list(share.keys()) == ["kv", "nv"]
    assert share == {
        "kv": {(1, 10): 0.0, (1, 20): 1.0, (2, 10): 0.0, (2, 20): 0.666667},
        "nv": {(1, 10): 0.0, (1, 20): 0.0, (2, 10): 1.0, (2, 20): 0.333333},
    }
    for table in (steps, points, share):
        assert list(table.keys()) == ["kv", "nv"]
        for cells in table.values():
            assert list(cells.keys()) == combos
    assert all(type(v) is int for cells in steps.values() for v in cells.values())
    assert all(type(v) is int for cells in points.values() for v in cells.values())
    assert all(type(v) is float for cells in share.values() for v in cells.values())

    # 单轴 A：同列多点（(1,10)/(1,20) 同在 A=1 列）points 每点计 1；share 列合计 = 该列全部原因次数合计
    assert pivot("steps", ["a"]) == {
        "kv": {(1,): 2, (2,): 2},
        "nv": {(1,): 0, (2,): 4},
    }
    assert pivot("points", ["a"]) == {
        "kv": {(1,): 1, (2,): 1},
        "nv": {(1,): 0, (2,): 2},
    }
    assert pivot("share", ["a"]) == {
        "kv": {(1,): 1.0, (2,): 0.333333},
        "nv": {(1,): 0.0, (2,): 0.666667},
    }

    # 自定义 reason_counts 回调：同列两点都有 x（points 计 2，steps 计 7）；count <= 0 忽略；列合计 12
    payload_pts = [
        SimpleNamespace(params={"A": 1, "B": 10}, payload={"x": 5, "zero": 0, "neg": -2}),
        SimpleNamespace(params={"A": 1, "B": 10}, payload={"x": 2, "y": 1}),
        SimpleNamespace(params={"A": 1, "B": 20}, payload={"y": 4}),
    ]

    def pv(metric):
        return pivot_blocked_reasons(
            payload_pts,
            axis_names,
            axis_values,
            ["A"],
            canonicalize=str.upper,
            reason_counts=lambda p: p.payload,
            metric=metric,
        )

    assert pv("steps") == {"x": {(1,): 7, (2,): 0}, "y": {(1,): 5, (2,): 0}}
    assert pv("points") == {"x": {(1,): 2, (2,): 0}, "y": {(1,): 2, (2,): 0}}
    assert pv("share") == {"x": {(1,): 0.583333, (2,): 0.0}, "y": {(1,): 0.416667, (2,): 0.0}}

    # 稀疏点集（非笛卡尔）：不在 axis_values 展开列里的点整点跳过、没点的列补 0 / 0.0
    sparse = [
        SimpleNamespace(params={"A": 1, "B": 10}, payload={"kv": 2}),
        SimpleNamespace(params={"A": 2, "B": 30}, payload={"kv": 5, "nv": 1}),
        SimpleNamespace(params={"A": 2, "B": 30}, payload={"ghost": 7}),
    ]

    def sp(metric):
        return pivot_blocked_reasons(
            sparse,
            axis_names,
            axis_values,
            ["a", "b"],
            canonicalize=str.upper,
            reason_counts=lambda p: p.payload,
            metric=metric,
        )

    assert sp("steps") == {"kv": {(1, 10): 2, (1, 20): 0, (2, 10): 0, (2, 20): 0}}
    assert sp("points") == {"kv": {(1, 10): 1, (1, 20): 0, (2, 10): 0, (2, 20): 0}}
    assert sp("share") == {"kv": {(1, 10): 1.0, (1, 20): 0.0, (2, 10): 0.0, (2, 20): 0.0}}

    # 空点集 / 空生成器 / 全部 count <= 0 → 三种口径都 {}
    zero_pts = [SimpleNamespace(params={"A": 1, "B": 10}, lmkd_blocked_reason_counts={"k": 0, "n": -1})]
    for metric in PIVOT_METRICS:
        assert (
            pivot_blocked_reasons([], axis_names, axis_values, ["A"], canonicalize=str.upper, metric=metric)
            == {}
        )
        assert (
            pivot_blocked_reasons(
                (p for p in []), axis_names, axis_values, ["A"], canonicalize=str.upper, metric=metric
            )
            == {}
        )
        assert (
            pivot_blocked_reasons(
                zero_pts, axis_names, axis_values, ["A"], canonicalize=str.upper, metric=metric
            )
            == {}
        )

    # 生成器 points 与列表结果一致（只遍历一遍）
    for metric in ("steps", "points", "share"):
        gen = pivot_blocked_reasons(
            (p for p in pts), axis_names, axis_values, ["A", "B"], canonicalize=str.upper, metric=metric
        )
        assert gen == pivot(metric)

    # 副本隔离：改返回值不影响下一次调用 / 入参
    snap_share = pivot("share")
    snap_points = pivot("points")
    share["kv"][(1, 20)] = 9.0
    share["nv"].clear()
    points["kv"][(1, 20)] = 9
    assert pivot("share") == snap_share
    assert pivot("points") == snap_points
    assert pivot("share") is not snap_share
    assert pivot("points") is not snap_points
    assert pts[1].lmkd_blocked_reason_counts == {"kv": 2}
