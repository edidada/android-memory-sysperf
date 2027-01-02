"""整机联动跨点网格的区间 / 多取值切片（knowledge/04 第 4.22 节，7.37）。

覆盖：新模块 `memcg_global_slice`（`AxisWindow` / `spec_matches` / `slice_points`）与
`MemcgGlobalWhatIfResult.slice_grid(criteria=None, **kwargs)`、
`MemcgGlobalCostBenefitReport.slice_grid(criteria=None, **kwargs)`：

- 走查 ED：what-if G3 网格（`link.lmkd.min_adj [800, 850, 900]` × `link.lmkd.kill_timeout_ms [0, 500, 1000]`，9 点）
  的多取值切片——`list / tuple / set / frozenset`、重复元素、多轴 AND、`criteria + kwargs` 覆盖、收窄取值按原
  `axis_values` 顺序、点对象复用、原网格不变、单值标量 == `subset`；
- 走查 EE：`AxisWindow` 区间——两端闭 / 单边开界 / 开区间端点 / 边界落在取值空档 / `lo == hi` 闭点区间 /
  浮点边界 / 两轴 AND，以及 `AxisWindow` 自身 `contains / matches` 与默认值相等；
- 走查 EF：`range` 切片——带步长 / 半开区间 / 负步长 / 整段覆盖 / 单值 range == subset / `range` × `AxisWindow` 混用；
- 走查 EG：链式切片（外层切片结果上再 `slice_grid`）、幂等（条件顺序不同收窄回原顺序）、点仍是原网格对象、
  子网格上 `values / export / kill_attribution / block_reason_attribution / kills_by_pid / kill_timeline / subset`
  照常可用（只断言结构不变量，不手算模拟结果）、原网格 / 中间子网格不变；
- 走查 EH：校验与报错文案（空条件 / 非映射 / 未知轴语法 / 轴不属于本网格 / 标量越界 / 空多取值 / 成员越界 /
  range 无匹配 / 区间无匹配 / dict 条件不支持 / `AxisWindow` 构造校验 7 类）；
- 走查 EI：`slice_points` 纯函数（假点对象 / `canonicalize` 回调 / 非笛卡尔点集的「过滤后没有任何点」防御路径 /
  未知轴 / 空条件 / 非映射）与 `spec_matches` 单值谓词（标量、多取值、range、区间、bool / 字符串 / None 边界、
  dict 条件报错）；
- 走查 EJ：代价-收益报告 `slice_grid`（DI 3 行报告：多取值 / 关键字 + `AxisWindow` / `range` / 单值 == `subset` /
  多字段 AND / 子报告视图与导出 / 6 类报错；`lmkd=None` 基线报告；what-if CN 底座 bool 轴 `kill_heaviest`
  多取值与等值，`AxisWindow` / `range` 对 bool 轴报「没有匹配任何取值」）。

数值全部由 `memcg_global_whatif.py` / `memcg_global_cost_benefit.py` 的确定性规则给出（与 7.29 走查 CI / 7.33 走查
DF ~ DI / 7.34 走查 DL ~ DP / 7.36 走查 DX ~ EC 同底座）；切片断言只看参数组合 / 轴取值收窄 / 对象身份 / 视图结构
不变量，不依赖 pytest 以外任何库。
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
from sysperf.memcg_global_cost_benefit import (
    REPORT_SLICE_FIELDS,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_slice import (
    AxisWindow,
    slice_points,
    spec_matches,
)
from sysperf.memcg_global_whatif import (
    aggregate_kill_timeline,
    run_memcg_global_grid,
)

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


def _grid3():
    """本轮主网格 G3：`min_adj [800, 850, 900]` × `kill_timeout_ms [0, 500, 1000]`（9 点，min_adj 外层）。"""
    return _run({MIN_ADJ: [800, 850, 900], TIMEOUT: [0, 500, 1000]})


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
# 代价-收益报告底座（7.36 走查 DI / EA / EC）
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
    """lmkd=None 基线报告：low (500,) × protect (True,) 1 行。"""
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


def _combos(min_adjs, timeouts):
    """G3 网格的点参数期望：min_adj 外层、timeout 内层（与 axes 字典顺序 + itertools.product 一致）。"""
    return [{MIN_ADJ: a, TIMEOUT: t} for a in min_adjs for t in timeouts]


def _params(result):
    return [dict(p.params) for p in result.points]


# ---------------------------------------------------------------------------
# 走查 ED：多取值切片（list / tuple / set / frozenset）
# ---------------------------------------------------------------------------


def test_slice_grid_multi_value():
    """走查 ED：G3 网格多取值切片——原网格顺序、收窄按原 axis_values 顺序、点复用、原网格不变、单值 == subset。"""
    g = _grid3()
    all_values = {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 500, 1000)}
    assert len(g) == 9
    assert g.axis_names == (MIN_ADJ, TIMEOUT)
    assert g.axis_values == all_values

    # 1) list [900, 800]：条件顺序无关，保留点是原网格顺序 (800, ...) 再 (900, ...)
    s = g.slice_grid({MIN_ADJ: [900, 800]})
    assert len(s) == 6
    assert _params(s) == _combos([800, 900], [0, 500, 1000])
    assert s.axis_names == g.axis_names
    assert s.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 500, 1000)}
    ids = {id(p) for p in g.points}
    assert all(id(p) in ids for p in s.points)
    assert len(g) == 9 and g.axis_values == all_values

    # 2) set / frozenset / tuple 三种容器同效；set 也可以走 ** 关键字展开轴名
    s_set = g.slice_grid(**{MIN_ADJ: {900, 800}})
    assert _params(s_set) == _params(s)
    assert s_set.axis_values == s.axis_values
    s_frozen = g.slice_grid({MIN_ADJ: frozenset({800, 850})})
    assert len(s_frozen) == 6
    assert _params(s_frozen) == _combos([800, 850], [0, 500, 1000])
    assert s_frozen.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 500, 1000)}
    s_tuple = g.slice_grid({MIN_ADJ: (850,)})
    assert len(s_tuple) == 3
    assert _params(s_tuple) == _combos([850], [0, 500, 1000])
    assert s_tuple.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 500, 1000)}

    # 3) 重复元素不重复留点
    s_dup = g.slice_grid({MIN_ADJ: [800, 800, 850]})
    assert len(s_dup) == 6
    assert _params(s_dup) == _combos([800, 850], [0, 500, 1000])
    assert s_dup.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 500, 1000)}

    # 4) 两轴多取值 AND：min_adj [800, 900] × timeout (0, 1000)
    s_and = g.slice_grid({MIN_ADJ: [800, 900], TIMEOUT: (0, 1000)})
    assert len(s_and) == 4
    assert _params(s_and) == _combos([800, 900], [0, 1000])
    assert s_and.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 1000)}

    # 5) criteria + kwargs 同名轴：关键字参数覆盖
    s_override = g.slice_grid({MIN_ADJ: [800, 900]}, **{MIN_ADJ: 850})
    assert len(s_override) == 3
    assert _params(s_override) == _combos([850], [0, 500, 1000])
    assert s_override.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 500, 1000)}

    # 6) 单值标量 == subset（轴名、收窄、点对象逐一相同）
    s_one = g.slice_grid({MIN_ADJ: 850})
    sub_one = g.subset({MIN_ADJ: 850})
    assert s_one.axis_names == sub_one.axis_names
    assert s_one.axis_values == sub_one.axis_values
    assert _params(s_one) == _params(sub_one) == _combos([850], [0, 500, 1000])
    assert all(a is b for a, b in zip(s_one.points, sub_one.points))
    assert len(g) == 9 and g.axis_values == all_values


# ---------------------------------------------------------------------------
# 走查 EE：AxisWindow 区间切片
# ---------------------------------------------------------------------------


def test_slice_grid_window():
    """走查 EE：AxisWindow 闭区间 / 单边 / 开界端点 / 空档边界 / 闭点区间 / 浮点边界 / 两轴 AND 与对象语义。"""
    g = _grid3()

    # 两端闭：800 <= v <= 850
    w = g.slice_grid({MIN_ADJ: AxisWindow(800, 850)})
    assert _params(w) == _combos([800, 850], [0, 500, 1000])
    assert w.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 500, 1000)}

    # 单边：v >= 850 / v <= 800
    lo = g.slice_grid({MIN_ADJ: AxisWindow(lo=850)})
    assert _params(lo) == _combos([850, 900], [0, 500, 1000])
    assert lo.axis_values == {MIN_ADJ: (850, 900), TIMEOUT: (0, 500, 1000)}
    hi = g.slice_grid({MIN_ADJ: AxisWindow(hi=800)})
    assert _params(hi) == _combos([800], [0, 500, 1000])
    assert hi.axis_values[MIN_ADJ] == (800,)

    # 开区间端点：800 <= v < 850 → 只留 800；850 < v <= 900 → 只留 900
    w2 = g.slice_grid({MIN_ADJ: AxisWindow(lo=800, hi=850, hi_inclusive=False)})
    assert _params(w2) == _combos([800], [0, 500, 1000])
    w3 = g.slice_grid({MIN_ADJ: AxisWindow(lo=850, hi=900, lo_inclusive=False)})
    assert _params(w3) == _combos([900], [0, 500, 1000])

    # 边界落在轴取值空档：810 <= v <= 860 → 860 以内的取值只有 850
    w4 = g.slice_grid({MIN_ADJ: AxisWindow(lo=810, hi=860)})
    assert _params(w4) == _combos([850], [0, 500, 1000])
    assert w4.axis_values[MIN_ADJ] == (850,)

    # lo == hi 且两端闭：合法的一次点区间
    w5 = g.slice_grid({MIN_ADJ: AxisWindow(lo=850, hi=850)})
    assert _params(w5) == _combos([850], [0, 500, 1000])

    # 浮点边界：849.5 <= v <= 900.5 → 850 / 900
    w6 = g.slice_grid({MIN_ADJ: AxisWindow(lo=849.5, hi=900.5)})
    assert _params(w6) == _combos([850, 900], [0, 500, 1000])

    # 两轴 AND：min_adj >= 850 × timeout <= 500
    w7 = g.slice_grid({MIN_ADJ: AxisWindow(lo=850), TIMEOUT: AxisWindow(hi=500)})
    assert _params(w7) == _combos([850, 900], [0, 500])
    assert w7.axis_values == {MIN_ADJ: (850, 900), TIMEOUT: (0, 500)}

    # AxisWindow 自身：默认值相等、contains 细则（只认非 bool 数值）、matches 保序
    win = AxisWindow(800, 900)
    assert win == AxisWindow(lo=800, hi=900, lo_inclusive=True, hi_inclusive=True)
    assert win.contains(800) is True and win.contains(900) is True and win.contains(850.0) is True
    assert win.contains(799) is False and win.contains(901) is False
    assert win.contains(True) is False and win.contains(False) is False
    assert win.contains("850") is False and win.contains(None) is False
    assert AxisWindow(0, 10).contains(True) is False
    assert AxisWindow(lo=850).contains(849) is False and AxisWindow(lo=850).contains(850) is True
    assert AxisWindow(lo=800, lo_inclusive=False).contains(800) is False
    assert AxisWindow(lo=800, lo_inclusive=False).contains(801) is True
    assert AxisWindow(hi=800, hi_inclusive=False).contains(800) is False
    assert AxisWindow(hi=800, hi_inclusive=False).contains(799) is True
    assert win.matches((1000, 799, 800, 850, 900, 901)) == (800, 850, 900)
    assert AxisWindow(lo=850).matches((800, 850, 900)) == (850, 900)
    assert win.matches(()) == ()


# ---------------------------------------------------------------------------
# 走查 EF：range 切片
# ---------------------------------------------------------------------------


def test_slice_grid_range():
    """走查 EF：range 半开区间 / 步长 / 负步长 / 整段覆盖 / 整轴 range 与单值 == subset / range × 区间混用。"""
    g = _grid3()

    # range(800, 901, 50) → 800 / 850 / 900：整段全留、轴取值原样
    r_all = g.slice_grid({MIN_ADJ: range(800, 901, 50)})
    assert _params(r_all) == _combos([800, 850, 900], [0, 500, 1000])
    assert r_all.axis_values == g.axis_values

    # 半开：range(800, 900) → 800 / 850（不含 900）
    r_half = g.slice_grid({MIN_ADJ: range(800, 900)})
    assert _params(r_half) == _combos([800, 850], [0, 500, 1000])
    assert r_half.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 500, 1000)}

    # 尾段：range(850, 901) → 850 / 900
    r_tail = g.slice_grid({MIN_ADJ: range(850, 901)})
    assert _params(r_tail) == _combos([850, 900], [0, 500, 1000])

    # 中间只有 850 落在 [801, 899)
    r_mid = g.slice_grid({MIN_ADJ: range(801, 899)})
    assert _params(r_mid) == _combos([850], [0, 500, 1000])
    assert r_mid.axis_values[MIN_ADJ] == (850,)

    # 负步长：range(900, 799, -100) → 900 / 800，收窄仍按原轴线顺序 (800, 900)
    r_neg = g.slice_grid({MIN_ADJ: range(900, 799, -100)})
    assert _params(r_neg) == _combos([800, 900], [0, 500, 1000])
    assert r_neg.axis_values[MIN_ADJ] == (800, 900)

    # 对另一轴做 range：timeout range(0, 501, 500) → 0 / 500
    r_to = g.slice_grid({TIMEOUT: range(0, 501, 500)})
    assert _params(r_to) == _combos([800, 850, 900], [0, 500])
    assert r_to.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 500)}

    # 混用：min_adj range(850, 901) × timeout AxisWindow(hi=500) → 4 点
    r_mix = g.slice_grid({MIN_ADJ: range(850, 901), TIMEOUT: AxisWindow(hi=500)})
    assert _params(r_mix) == _combos([850, 900], [0, 500])
    assert r_mix.axis_values == {MIN_ADJ: (850, 900), TIMEOUT: (0, 500)}

    # 单值 range 与 subset 等价
    r_one = g.slice_grid({MIN_ADJ: range(850, 851)})
    sub_one = g.subset({MIN_ADJ: 850})
    assert r_one.axis_values == sub_one.axis_values
    assert _params(r_one) == _params(sub_one)
    assert all(a is b for a, b in zip(r_one.points, sub_one.points))


# ---------------------------------------------------------------------------
# 走查 EG：链式切片与子网格上的查询 / 视图 / 导出
# ---------------------------------------------------------------------------


def test_slice_grid_chaining_and_subgrid_views():
    """走查 EG：外层切片结果继续 slice_grid（链式 / 幂等）、点仍是原网格对象、子网格视图与导出照常可用。"""
    g = _grid3()
    a = g.slice_grid({MIN_ADJ: [800, 900]})
    assert len(a) == 6
    assert a.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 500, 1000)}

    # 第二层：在 A 上切 timeout range(0, 1000) → 0 / 500
    b = a.slice_grid({TIMEOUT: range(0, 1000)})
    assert len(b) == 4
    assert _params(b) == _combos([800, 900], [0, 500])
    assert b.axis_names == g.axis_names
    assert b.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 500)}

    # 子网格里的点仍是原网格的同一个不可变对象
    point = b.find({MIN_ADJ: 800, TIMEOUT: 0})
    assert point is g.points[0]

    # 幂等：条件顺序不同，收窄回原 axis_values 顺序（800 在 900 前）
    b2 = b.slice_grid({MIN_ADJ: [900, 800]})
    assert b2.axis_values == b.axis_values
    assert _params(b2) == _params(b)
    assert all(x is y for x, y in zip(b2.points, b.points))

    # 第三层：timeout >= 500 → 只留 timeout 500 的 2 个点
    c = b.slice_grid({TIMEOUT: AxisWindow(lo=500)})
    assert len(c) == 2
    assert _params(c) == _combos([800, 900], [500])
    assert c.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (500,)}

    # 子网格上查询 / 跨点视图 / 导出照常可用（结构不变量，不手算模拟结果）
    assert c.values("lmkd_kills") == [pt.summary["lmkd_kills"] for pt in c.points]
    attr = json.loads(c.export("kill_attribution"))
    assert len(attr) == sum(len(pt.lmkd_kill_records) for pt in c.points)
    assert all(row[MIN_ADJ] in (800, 900) and row[TIMEOUT] == 500 for row in attr)
    assert all(row["reason"] == "lmkd_under_min" for row in attr)
    barred = json.loads(c.export("blocked_reason_attribution"))
    expected_blocked = sum(
        1 for pt in c.points for n in pt.lmkd_blocked_reason_counts.values() if n > 0
    )
    assert len(barred) == expected_blocked
    assert all(row[MIN_ADJ] in (800, 900) and row[TIMEOUT] == 500 for row in barred)
    pid_view = c.kills_by_pid()
    assert sum(e["kills"] for e in pid_view.values()) == len(attr)
    assert c.kill_timeline() == aggregate_kill_timeline(
        pt.lmkd_kill_records for pt in c.points
    )
    # 子网格里已有击杀（(800, 500) 与 (900, 500) 都满足整机缺口至少 1 杀）→ 导出视图非空
    assert len(attr) >= 1
    assert set(pid_view) <= {101, 102}

    # C 上 subset（7.34）照常可用
    one = c.subset({MIN_ADJ: 900})
    assert len(one) == 1
    assert _params(one) == _combos([900], [500])
    assert one.points[0] is g.find({MIN_ADJ: 900, TIMEOUT: 500})

    # 原网格 / 中间子网格都不被修改
    assert len(g) == 9
    assert g.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 500, 1000)}
    assert len(a) == 6 and a.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 500, 1000)}
    assert len(b) == 4 and b.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 500)}


# ---------------------------------------------------------------------------
# 走查 EH：slice_grid 校验与 AxisWindow 构造校验
# ---------------------------------------------------------------------------


def test_slice_grid_validation():
    """走查 EH：条件形态 / 轴名 / 取值 / 多取值 / range / 区间 / dict 条件的报错文案与 AxisWindow 7 类构造校验。"""
    g = _grid3()

    # 空条件 / 非映射
    with pytest.raises(ValueError) as ei:
        g.slice_grid()
    assert str(ei.value) == "slice_grid 至少需要一个轴条件"
    with pytest.raises(ValueError) as ei:
        g.slice_grid({})
    assert str(ei.value) == "slice_grid 至少需要一个轴条件"
    with pytest.raises(ValueError) as ei:
        g.slice_grid([(MIN_ADJ, 800)])
    assert str(ei.value) == "切片条件必须是 轴名 → 取值 映射"

    # 轴名无法解析（parse_global_axis 报错原样抛出）/ 语法合法但不属于本网格
    with pytest.raises(ValueError) as ei:
        g.slice_grid({"link.lmkd.nope": 800})
    assert str(ei.value) == (
        "未知的 LinkLmkdConfig 轴字段: link.lmkd.nope（支持 link.lmkd.min_adj、kill_timeout_ms 或 kill_heaviest）"
    )
    with pytest.raises(ValueError) as ei:
        g.slice_grid({"link.low_kb": 500})
    assert str(ei.value) == (
        f"未知轴 'link.low_kb'（本网格的轴: {MIN_ADJ}, {TIMEOUT}）"
    )

    # 标量越界
    with pytest.raises(ValueError) as ei:
        g.slice_grid({MIN_ADJ: 999})
    assert str(ei.value) == (
        f"轴 {MIN_ADJ!r} 的取值 999 不在本网格里（可选: [800, 850, 900]）"
    )

    # 空多取值（4 种容器）
    for empty in ([], (), set(), frozenset()):
        with pytest.raises(ValueError) as ei:
            g.slice_grid({MIN_ADJ: empty})
        assert str(ei.value) == f"轴 {MIN_ADJ!r} 的多取值切片不能为空"

    # 多取值里有越界成员
    with pytest.raises(ValueError) as ei:
        g.slice_grid({MIN_ADJ: [800, 999]})
    assert str(ei.value) == (
        f"轴 {MIN_ADJ!r} 的取值 999 不在本网格里（可选: [800, 850, 900]）"
    )

    # range 没有匹配到任何取值
    with pytest.raises(ValueError) as ei:
        g.slice_grid({MIN_ADJ: range(100, 200)})
    assert str(ei.value) == (
        f"轴 {MIN_ADJ!r} 的 range 切片 range(100, 200) 没有匹配任何取值（可选: [800, 850, 900]）"
    )

    # AxisWindow 没有匹配到任何取值（repr 带默认两端闭）
    bad_window = AxisWindow(100, 200)
    assert repr(bad_window) == (
        "AxisWindow(lo=100, hi=200, lo_inclusive=True, hi_inclusive=True)"
    )
    with pytest.raises(ValueError) as ei:
        g.slice_grid({MIN_ADJ: bad_window})
    assert str(ei.value) == (
        f"轴 {MIN_ADJ!r} 的区间切片 "
        "AxisWindow(lo=100, hi=200, lo_inclusive=True, hi_inclusive=True) "
        "没有匹配任何取值（可选: [800, 850, 900]）"
    )

    # dict 切片条件不支持
    with pytest.raises(ValueError) as ei:
        g.slice_grid({MIN_ADJ: {"a": 1}})
    assert str(ei.value) == (
        f"轴 {MIN_ADJ!r} 的切片条件 {{'a': 1}} 不支持"
        "（支持标量等值、list/tuple/set/frozenset 多取值、range 或 AxisWindow 区间）"
    )

    # AxisWindow 自身 7 类构造校验
    cases = [
        (lambda: AxisWindow(), "AxisWindow 至少要给 lo 或 hi 之一"),
        (lambda: AxisWindow(lo=800, lo_inclusive=1), "AxisWindow 的 lo_inclusive / hi_inclusive 必须是 bool"),
        (lambda: AxisWindow(lo=True, hi=5), "AxisWindow 的 lo 必须是数值或 None，得到 True"),
        (lambda: AxisWindow(hi="900"), "AxisWindow 的 hi 必须是数值或 None，得到 '900'"),
        (lambda: AxisWindow(lo=900, hi=800), "AxisWindow 区间非法：lo=900 大于 hi=800"),
        (lambda: AxisWindow(lo=800, hi=800, lo_inclusive=False), "AxisWindow 区间为空：lo == hi（800）但至少一端为开区间"),
        (lambda: AxisWindow(lo=float("nan"), hi=900), "AxisWindow 区间非法：lo=nan 大于 hi=900"),
    ]
    for build, message in cases:
        with pytest.raises(ValueError) as ei:
            build()
        assert str(ei.value) == message

    # 全部报错都不改原网格
    assert len(g) == 9
    assert g.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 500, 1000)}


# ---------------------------------------------------------------------------
# 走查 EI：slice_points 纯函数与 spec_matches 单值谓词
# ---------------------------------------------------------------------------


def _pt(**params):
    return SimpleNamespace(params=params)


def test_slice_points_pure_and_spec_matches():
    """走查 EI：纯函数 slice_points（假点 / canonicalize 回调 / 防御路径报错）与 spec_matches 单值谓词细则。"""
    pts = (_pt(a=1), _pt(a=2), _pt(a=3))

    # 多取值：保序 + 复用点对象 + 收窄按原 axis_values 顺序
    kept, narrowed = slice_points(pts, ("a",), {"a": (1, 2, 3)}, {"a": [3, 2]})
    assert isinstance(kept, tuple) and isinstance(narrowed, dict)
    assert kept == (pts[1], pts[2])
    assert kept[0] is pts[1] and kept[1] is pts[2]
    assert narrowed == {"a": (2, 3)}

    # range / AxisWindow / 标量
    kept_r, narrowed_r = slice_points(pts, ("a",), {"a": (1, 2, 3)}, {"a": range(1, 3)})
    assert kept_r == (pts[0], pts[1]) and narrowed_r == {"a": (1, 2)}
    kept_w, narrowed_w = slice_points(pts, ("a",), {"a": (1, 2, 3)}, {"a": AxisWindow(lo=2)})
    assert kept_w == (pts[1], pts[2]) and narrowed_w == {"a": (2, 3)}
    kept_e, narrowed_e = slice_points(pts, ("a",), {"a": (1, 2, 3)}, {"a": 2})
    assert kept_e == (pts[1],) and narrowed_e == {"a": (2,)}

    # canonicalize 回调（None = 键已是规范轴名）
    pts_up = (_pt(A=1), _pt(A=2), _pt(A=3))
    kept_c, narrowed_c = slice_points(
        pts_up, ("A",), {"A": (1, 2, 3)}, {"a": 2}, canonicalize=str.upper
    )
    assert kept_c == (pts_up[1],) and narrowed_c == {"A": (2,)}

    # 防御路径：各轴规则单独都过、但点集不是笛卡尔积 → 过滤后没有任何点
    with pytest.raises(ValueError) as ei:
        slice_points((_pt(a=1),), ("a",), {"a": (1, 2)}, {"a": 2})
    assert str(ei.value) == "按条件 {a=2} 过滤后没有任何点"
    with pytest.raises(ValueError) as ei:
        slice_points(pts, ("a",), {"a": (1, 2, 3)}, {})
    assert str(ei.value) == "slice_grid 至少需要一个轴条件"
    with pytest.raises(ValueError) as ei:
        slice_points(pts, ("a",), {"a": (1, 2, 3)}, [("a", 2)])
    assert str(ei.value) == "切片条件必须是 轴名 → 取值 映射"
    with pytest.raises(ValueError) as ei:
        slice_points(pts, ("a",), {"a": (1, 2, 3)}, {"b": 1})
    assert str(ei.value) == "未知轴 'b'（本网格的轴: a）"

    # spec_matches：标量 / 多取值 / range / AxisWindow
    assert spec_matches(800, 800) is True and spec_matches(800, 850) is False
    assert spec_matches([800, 900], 850) is False and spec_matches([800, 900], 900) is True
    assert spec_matches((850,), 850) is True and spec_matches({800, 900}, 800) is True
    assert spec_matches(frozenset({850}), 850) is True
    assert spec_matches(frozenset({850}), 800) is False
    assert spec_matches(range(800, 900), 850) is True
    assert spec_matches(range(800, 900), 900) is False
    assert spec_matches(range(0, 501, 500), 500) is True
    assert spec_matches(range(0, 501, 500), 100) is False
    assert spec_matches(AxisWindow(800, 900), 900) is True
    assert spec_matches(AxisWindow(800, 900, hi_inclusive=False), 900) is False
    assert spec_matches(AxisWindow(lo=850), 849) is False
    assert spec_matches(AxisWindow(lo=850), 850) is True
    assert spec_matches(True, True) is True and spec_matches(True, False) is False
    assert spec_matches("adj", "adj") is True and spec_matches("adj", "cost") is False

    # range / AxisWindow 只匹配非 bool 数值：bool / 字符串 / None 一律不匹配
    assert spec_matches(range(0, 2), True) is False
    assert spec_matches(range(0, 2), False) is False
    assert spec_matches(AxisWindow(0, 1), True) is False
    assert spec_matches(range(0, 10), "5") is False
    assert spec_matches(AxisWindow(0, 10), None) is False

    # 不支持的 dict 条件
    with pytest.raises(ValueError) as ei:
        spec_matches({"a": 1}, 1)
    assert str(ei.value) == (
        "切片条件 {'a': 1} 不支持"
        "（支持标量等值、list/tuple/set/frozenset 多取值、range 或 AxisWindow 区间）"
    )


# ---------------------------------------------------------------------------
# 走查 EJ：代价-收益报告 slice_grid 与 what-if bool 轴
# ---------------------------------------------------------------------------


def test_slice_cost_benefit_and_bool_axis():
    """走查 EJ：DI 报告 slice_grid（多取值 / 区间 / range / 单值 == subset / 多字段 AND / 报错）+ lmkd=None 基线 + bool 轴。"""
    # 字段常量：11 个行字段（顺序 = _row_view(row).params 键序）
    assert REPORT_SLICE_FIELDS == (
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

    # ---- DI 3 行报告：low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000) ----
    report = _ct_report()
    assert len(report) == 3
    assert report.axis_names == ("link.low_kb", "link.protect_low", "link.lmkd.kill_timeout_ms")
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)

    # 1) 多取值 [0, 2000]：留第 1 / 第 3 行（复用原行对象），其余轴收窄成出现过的取值
    s = report.slice_grid({"lmkd_kill_timeout_ms": [0, 2000]})
    assert len(s) == 2
    assert s.rows == (report.rows[0], report.rows[2])
    assert s.rows[0] is report.rows[0] and s.rows[1] is report.rows[2]
    assert s.lmkd_kill_timeout_ms == (0, 2000)
    assert s.low_kb == (500,) and s.protect_low == (True,)
    assert s.lmkd_min_adj == () and s.lmkd_kill_heaviest == ()
    assert s.compressibility_group is None
    assert s.grid is not report.grid
    assert s.grid.axis_values["link.lmkd.kill_timeout_ms"] == (0, 2000)
    assert s.axis_names == report.axis_names
    # 原报告不被修改
    assert len(report) == 3 and report.lmkd_kill_timeout_ms == (0, 1000, 2000)

    # 2) 关键字 + AxisWindow：timeout >= 1000 → 1000 / 2000
    w = report.slice_grid(lmkd_kill_timeout_ms=AxisWindow(lo=1000))
    assert w.rows == (report.rows[1], report.rows[2])
    assert w.lmkd_kill_timeout_ms == (1000, 2000)
    assert w.low_kb == (500,) and w.protect_low == (True,)

    # range(0, 1001, 1000) → 0 / 1000
    w2 = report.slice_grid({"lmkd_kill_timeout_ms": range(0, 1001, 1000)})
    assert w2.rows == (report.rows[0], report.rows[1])
    assert w2.lmkd_kill_timeout_ms == (0, 1000)

    # 3) 单值标量 == subset（整份报告逐字段相等）
    s_one = report.slice_grid({"lmkd_kill_timeout_ms": 1000})
    sub = report.subset(lmkd_kill_timeout_ms=1000)
    assert s_one == sub
    assert s_one.rows == (report.rows[1],)
    assert s_one.rows[0] is report.rows[1]
    assert s_one.lmkd_kill_timeout_ms == (1000,)

    # 4) 多字段 AND：low_kb 区间 400~600 × protect_low [True] × timeout [0, 2000]
    s_multi = report.slice_grid(
        {
            "low_kb": AxisWindow(lo=400, hi=600),
            "protect_low": [True],
            "lmkd_kill_timeout_ms": [0, 2000],
        }
    )
    assert len(s_multi) == 2
    assert s_multi.rows == (report.rows[0], report.rows[2])
    assert s_multi.low_kb == (500,)
    assert s_multi.protect_low == (True,)
    assert s_multi.lmkd_kill_timeout_ms == (0, 2000)

    # 5) 子报告上查询 / 视图 / 导出 / subset 照常可用
    assert s_one.export("kill_attribution") == sub.export("kill_attribution")
    assert s_one.export("blocked_reasons", fmt="csv") == sub.export("blocked_reasons", fmt="csv")
    assert s_one.grid.kills_by_pid() == sub.grid.kills_by_pid()
    assert s_one.grid.blocked_reasons() == sub.grid.blocked_reasons()
    assert s_one.find(low_kb=500, protect_low=True, lmkd_kill_timeout_ms=1000) is report.rows[1]

    # 6) 报告侧校验报错
    with pytest.raises(ValueError) as ei:
        report.slice_grid()
    assert str(ei.value) == "slice_grid 至少需要一个轴条件"
    with pytest.raises(ValueError) as ei:
        report.slice_grid({})
    assert str(ei.value) == "slice_grid 至少需要一个轴条件"
    with pytest.raises(ValueError) as ei:
        report.slice_grid([("low_kb", 500)])
    assert str(ei.value) == "切片条件必须是 行字段 → 取值 映射"
    with pytest.raises(ValueError) as ei:
        report.slice_grid({"nope": 1})
    assert str(ei.value) == (
        "未知的行字段 'nope'（可用: low_kb, protect_low, compress_ms_per_mb, swap_cost_some_per_mb, "
        "zram_compress_ms_per_mb, zram_compress_incompressible_ms_per_mb, "
        "zram_compress_some_per_compress_ms, group_compressibility, lmkd_min_adj, "
        "lmkd_kill_timeout_ms, lmkd_kill_heaviest）"
    )
    with pytest.raises(ValueError) as ei:
        report.slice_grid({"group_compressibility": [0.5]})
    assert str(ei.value) == "group_compressibility 切片需要本次扫描指定了 compressibility_group"
    with pytest.raises(ValueError) as ei:
        report.slice_grid({"lmkd_min_adj": [800]})
    assert str(ei.value) == (
        "本次扫描没有扫轴 'link.lmkd.min_adj'"
        "（已扫轴: link.low_kb, link.protect_low, link.lmkd.kill_timeout_ms）"
    )
    with pytest.raises(ValueError) as ei:
        report.slice_grid({"lmkd_kill_timeout_ms": 1500})
    assert str(ei.value) == (
        "轴 'link.lmkd.kill_timeout_ms' 的取值 1500 不在本网格里（可选: [0, 1000, 2000]）"
    )
    with pytest.raises(ValueError) as ei:
        report.slice_grid({"lmkd_kill_timeout_ms": []})
    assert str(ei.value) == "轴 'link.lmkd.kill_timeout_ms' 的多取值切片不能为空"

    # 7) lmkd=None 基线报告：low (500,) × protect (True,) 1 行
    plain = _plain_report()
    assert len(plain) == 1
    ps = plain.slice_grid({"low_kb": AxisWindow(lo=400, hi=600)})
    assert len(ps) == 1 and ps.rows == (plain.rows[0],) and ps.rows[0] is plain.rows[0]
    assert ps.low_kb == (500,) and ps.protect_low == (True,)
    assert ps.lmkd_kill_timeout_ms == () and ps.grid.axis_names == plain.axis_names
    pw = plain.slice_grid({"protect_low": [True], "low_kb": range(500, 501)})
    assert pw.rows == plain.rows
    assert pw.grid.axis_values == plain.grid.axis_values
    assert len(plain) == 1

    # 8) what-if bool 轴（CN 底座 kill_heaviest [True, False]）：多取值 / 单值 == subset；区间 / range 对 bool 轴无匹配
    cn = _cn_scan()
    assert len(cn) == 2 and cn.axis_values == {HEAVIEST: (True, False)}
    cn_false = cn.slice_grid({HEAVIEST: [False]})
    assert len(cn_false) == 1
    assert cn_false.points[0].params == {HEAVIEST: False}
    assert cn_false.points[0] is cn.points[1]
    assert cn_false.axis_values == {HEAVIEST: (False,)}
    cn_false_sub = cn.subset({HEAVIEST: False})
    assert cn_false.axis_values == cn_false_sub.axis_values
    assert cn_false.points[0] is cn_false_sub.points[0]
    assert _params(cn.slice_grid({HEAVIEST: {True, False}})) == _params(cn)
    assert cn.slice_grid({HEAVIEST: True}).points[0] is cn.points[0]
    for bad in (AxisWindow(0, 1), range(0, 2)):
        with pytest.raises(ValueError) as ei:
            cn.slice_grid({HEAVIEST: bad})
        assert str(ei.value).startswith(f"轴 {HEAVIEST!r} 的")
        assert str(ei.value).endswith("没有匹配任何取值（可选: [True, False]）")
    assert len(cn) == 2
