"""整机联动跨点网格的派生指标过滤（knowledge/04 第 4.26 节，7.41）。

覆盖 `memcg_global_filter`（`FILTER_OPS`、`MetricWhere`、`normalize_where`、`describe_where`、
`metric_matches`、`filter_by_metrics`、`narrow_axis_values`）与两层对象的
`filter_grid(where=None, *, criteria=None, **kwargs)`（`MemcgGlobalWhatIfResult` / `MemcgGlobalCostBenefitReport`）：

- 走查 FE：what-if CP 2×2 网格（`min_adj [800, 850] × kill_timeout_ms [0, 1000]`，`lmkd_kills [2, 2, 1, 1]`、
  `lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）——6 个运算符、四种条件写法等价、
  返回新对象 / 点复用保序 / 轴收窄、全保留也是新对象、多条件 AND 混写、派生指标 `first_under_min_step`、
  原结果不变；
- 走查 FF：what-if 叠加 `subset` 轴条件（`criteria` 映射 / 关键字参数）、只给轴条件等价 `subset`、
  空序列 `where` 视为无指标条件、子网格再 `filter_grid`、链式过滤与一次性多条件一致、过滤后子网格上的
  查询 / 透视 / 导出照常可用、轴条件先于指标条件校验、报错文案；
- 走查 FG：`None` 取值与 `lmkd=None` 基线——`== None` / `!= None`、大小比较报错、空结果报错、未知指标报错、
  bool 指标 `protect_low` 的 `==` / `!=` 与一侧非 bool 的报错；
- 走查 FH：pure 层 `MetricWhere` / `normalize_where` / `describe_where` / `metric_matches` /
  `filter_by_metrics` / `narrow_axis_values`——构造期校验、frozen、6 个运算符、`NaN` / `None` / `bool` /
  类型不可比较、短路求值、生成器入参、幂等、错误文案逐字；
- 走查 FI：代价-收益报告 DI 3 行（`low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`，
  `lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`under_min_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout
  [0, 2, 3]`）——按指标过滤行、轴元组属性收窄、`grid` 与保留行 1:1 复用、子报告视图可用、叠加 `slice_grid`
  行条件、只给行条件等价 `slice_grid`、空结果 / 未知指标 / `first_under_min_step` 不在行摘要报错、
  `lmkd=None` 基线、原报告不变；
- 走查 FJ：报错与优先级汇总（`filter_grid` 无任何条件、条件格式 / 运算符 / 阈值 / 映射键 / 元组长度报错、
  连续报错不改原结果）。
"""
import json
from dataclasses import FrozenInstanceError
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
from sysperf.memcg_global_filter import (
    FILTER_OPS,
    MetricWhere,
    describe_where,
    filter_by_metrics,
    metric_matches,
    narrow_axis_values,
    normalize_where,
)
from sysperf.memcg_global_whatif import (
    MetricWhere as WhatIfMetricWhere,
    run_memcg_global_grid,
)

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
    """走查 CP / CU / EW / FE 的 2×2 网格：min_adj [800, 850] × kill_timeout_ms [0, 1000]。"""
    return _run({MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]})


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


def _cp_params(res):
    return [(p.params[MIN_ADJ], p.params[TIMEOUT]) for p in res.points]


def _val_err(fn):
    with pytest.raises(ValueError) as ei:
        fn()
    return str(ei.value)


# ---------------------------------------------------------------------------
# 走查 FE：what-if CP 2×2 网格上的派生指标过滤
# ---------------------------------------------------------------------------


def test_metric_filter_whatif_operators():
    """走查 FE：CP 2×2 —— 6 个运算符、四种写法等价、返回新对象 / 点复用 / 轴收窄、多条件 AND、派生指标。"""
    res = _cp_scan()
    assert len(res) == 4
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    before_axes = dict(res.axis_values)
    before_pts = tuple(res.points)

    assert FILTER_OPS == ("==", "!=", "<", "<=", ">", ">=")
    # 公开导出：whatif 模块也导出同一个 MetricWhere
    assert WhatIfMetricWhere is MetricWhere

    # 6 个运算符（lmkd_kills [2, 2, 1, 1]）
    assert _cp_params(res.filter_grid(MetricWhere("lmkd_kills", "==", 1))) == [(850, 0), (850, 1000)]
    assert _cp_params(res.filter_grid(MetricWhere("lmkd_kills", "!=", 1))) == [(800, 0), (800, 1000)]
    assert _cp_params(res.filter_grid(MetricWhere("lmkd_kills", "<", 2))) == [(850, 0), (850, 1000)]
    assert _cp_params(res.filter_grid(MetricWhere("lmkd_kills", "<=", 1))) == [(850, 0), (850, 1000)]
    assert _cp_params(res.filter_grid(MetricWhere("lmkd_kills", ">", 1))) == [(800, 0), (800, 1000)]
    assert _cp_params(res.filter_grid(MetricWhere("lmkd_kills", ">=", 2))) == [(800, 0), (800, 1000)]

    # 四种条件写法（MetricWhere / 映射 / 三元组 / 三元组 list）结果逐字段一致
    expected = res.filter_grid(MetricWhere("lmkd_kills", ">=", 2))
    for other in (
        res.filter_grid({"metric": "lmkd_kills", "op": ">=", "value": 2}),
        res.filter_grid(("lmkd_kills", ">=", 2)),
        res.filter_grid(["lmkd_kills", ">=", 2]),
        res.filter_grid([MetricWhere("lmkd_kills", ">=", 2)]),
    ):
        assert other is not expected
        assert other.points == expected.points
        assert other.axis_values == expected.axis_values

    # 返回新对象：点对象复用、axis_names 保留、axis_values 收窄且是新字典
    f = expected
    assert f is not res
    assert f.axis_names == res.axis_names == (MIN_ADJ, TIMEOUT)
    assert f.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1000)}
    assert f.axis_values is not res.axis_values
    assert f.points[0] is before_pts[0] and f.points[1] is before_pts[1]
    assert f.values("lmkd_kills") == [2, 2]
    assert f.values("lmkd_blocked_steps") == [0, 2]
    assert _cp_params(f) == [(800, 0), (800, 1000)]

    # 全保留时也是新对象
    allkept = res.filter_grid(MetricWhere("lmkd_kills", ">=", 1))
    assert allkept is not res
    assert allkept.points == before_pts
    assert allkept.axis_values == before_axes
    assert allkept.axis_values is not res.axis_values

    # 多条件 AND（MetricWhere + 三元组 + 映射混写）
    multi = res.filter_grid(
        [
            MetricWhere("lmkd_kills", "==", 2),
            ("lmkd_blocked_steps", ">=", 2),
            {"metric": "lmkd_blocked_steps", "op": "<=", "value": 2},
        ]
    )
    assert _cp_params(multi) == [(800, 1000)]
    assert multi.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1000,)}
    assert multi.values("lmkd_kills") == [2]
    assert multi.values("lmkd_blocked_steps") == [2]

    # 派生指标 first_under_min_step：point0 (800, 0) 为 None，其余 3 点为 1
    assert _cp_params(res.filter_grid(MetricWhere("first_under_min_step", "==", None))) == [(800, 0)]
    assert _cp_params(res.filter_grid(MetricWhere("first_under_min_step", "!=", None))) == [
        (800, 1000),
        (850, 0),
        (850, 1000),
    ]
    # 其它扁平化 summary 指标（点号键）也能直接当过滤条件：no_victim 次数 [0, 0, 3, 1]
    assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 3, 1]
    nv = res.filter_grid(MetricWhere("lmkd_blocked_reason_counts.no_victim", ">=", 1))
    assert _cp_params(nv) == [(850, 0), (850, 1000)]
    assert nv.values("lmkd_blocked_reason_counts.no_victim") == [3, 1]

    # 原结果不被修改
    assert len(res) == 4
    assert res.points == before_pts
    assert res.axis_values == before_axes


# ---------------------------------------------------------------------------
# 走查 FF：what-if 叠加轴条件（subset）、子网格链式过滤与报错优先级
# ---------------------------------------------------------------------------


def test_metric_filter_whatif_axis_criteria_and_chaining():
    """走查 FF：criteria / 关键字轴条件 + where 指标条件；只给轴条件等价 subset；子网格链式过滤；透视 / 导出照常。"""
    res = _cp_scan()

    # criteria 映射 + where
    c1 = res.filter_grid(MetricWhere("lmkd_kills", ">=", 1), criteria={MIN_ADJ: 800})
    assert _cp_params(c1) == [(800, 0), (800, 1000)]
    assert c1.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1000)}

    # 关键字轴条件 + where
    c2 = res.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 2), **{TIMEOUT: 1000})
    assert _cp_params(c2) == [(800, 1000), (850, 1000)]
    assert c2.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (1000,)}

    # criteria 与关键字同名轴：关键字优先（subset 口径）
    c3 = res.filter_grid(criteria={MIN_ADJ: 850, TIMEOUT: 0}, **{MIN_ADJ: 800})
    assert _cp_params(c3) == [(800, 0)]
    assert c3.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0,)}

    # 只给轴条件（where 缺省 / None / 空序列）等价于 subset，返回新对象
    ref = res.subset({MIN_ADJ: 850})
    for only in (
        res.filter_grid(criteria={MIN_ADJ: 850}),
        res.filter_grid(where=None, criteria={MIN_ADJ: 850}),
        res.filter_grid(where=[], criteria={MIN_ADJ: 850}),
        res.filter_grid(where=(), criteria={MIN_ADJ: 850}),
        res.filter_grid(where=iter([]), criteria={MIN_ADJ: 850}),
        res.filter_grid(where=[], **{MIN_ADJ: 850}),
    ):
        assert only is not res and only is not ref
        assert only.points == ref.points
        assert only.axis_values == ref.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
        assert _cp_params(only) == [(850, 0), (850, 1000)]

    # 子网格上再 filter_grid
    sub = res.subset(criteria={MIN_ADJ: 800})
    assert [p.params[TIMEOUT] for p in sub.points] == [0, 1000]
    sub_f = sub.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 2))
    assert [p.params[TIMEOUT] for p in sub_f.points] == [1000]
    assert sub_f.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1000,)}
    assert sub_f is not sub

    # 过滤后子网格上的查询 / 透视 / 导出照常可用
    f = res.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 2))
    assert _cp_params(f) == [(800, 1000), (850, 0), (850, 1000)]
    assert f.values("lmkd_kills") == [2, 1, 1]
    assert f.values("lmkd_blocked_steps") == [2, 3, 3]
    assert f.find({MIN_ADJ: 800, TIMEOUT: 1000}).params[TIMEOUT] == 1000
    pivot = f.blocked_reason_pivot([MIN_ADJ])
    assert list(pivot.keys()) == ["kill_timeout", "no_victim"]
    assert pivot == {
        "kill_timeout": {(800,): 2, (850,): 2},
        "no_victim": {(800,): 0, (850,): 4},
    }
    assert f.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share") == {
        "kill_timeout": {
            (800, 0): 0.0,
            (800, 1000): 1.0,
            (850, 0): 0.0,
            (850, 1000): 0.666667,
        },
        "no_victim": {
            (800, 0): 0.0,
            (800, 1000): 0.0,
            (850, 0): 1.0,
            (850, 1000): 0.333333,
        },
    }
    records = json.loads(f.export("kills_by_pid"))
    assert [r["pid"] for r in records] == [101, 102]
    assert records[0]["kills"] == 3
    assert records[0]["freed_kb_total"] == 300
    assert records[0]["ts_ms"] == [0, 0, 0]
    assert records[1]["kills"] == 1
    assert records[1]["freed_kb_total"] == 100
    assert records[1]["ts_ms"] == [1000]
    assert sum(r["kills"] for r in records) == sum(f.values("lmkd_kills")) == 4
    assert f.export_blocked_reason_pivot([MIN_ADJ], fmt="csv") == (
        "reason,link.lmkd.min_adj,count\n"
        "kill_timeout,800,2\n"
        "kill_timeout,850,2\n"
        "no_victim,800,0\n"
        "no_victim,850,4\n"
    )

    # 链式过滤 == 一次性多条件（点复用保序）
    chain = res.filter_grid(MetricWhere("lmkd_kills", ">=", 1)).filter_grid(
        MetricWhere("lmkd_blocked_steps", ">=", 3)
    )
    both = res.filter_grid(
        [MetricWhere("lmkd_kills", ">=", 1), MetricWhere("lmkd_blocked_steps", ">=", 3)]
    )
    assert _cp_params(chain) == [(850, 0), (850, 1000)]
    assert chain.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert both.points == chain.points
    assert both.axis_values == chain.axis_values

    # 轴条件里的 where 过滤后为空
    assert (
        _val_err(
            lambda: res.filter_grid(MetricWhere("lmkd_kills", ">=", 2), criteria={MIN_ADJ: 850})
        )
        == "按指标条件 lmkd_kills >= 2 过滤后没有任何点（当前子网格共 2 个点）"
    )
    # 多条条件都写出来（报错文案按顺序用 且 连接）
    assert (
        _val_err(
            lambda: res.filter_grid(
                [("lmkd_kills", ">=", 2), ("lmkd_blocked_steps", ">=", 2)], criteria={MIN_ADJ: 850}
            )
        )
        == "按指标条件 lmkd_kills >= 2 且 lmkd_blocked_steps >= 2 过滤后没有任何点（当前子网格共 2 个点）"
    )

    # 优先级：轴条件先于指标条件校验
    axis_err = _val_err(lambda: res.filter_grid("bogus", criteria={MIN_ADJ: 999}))
    assert "不在本网格里" in axis_err and "999" in axis_err
    where_err = _val_err(lambda: res.filter_grid("bogus", criteria={MIN_ADJ: 800}))
    assert where_err == (
        '指标条件 \'bogus\' 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    # 空 criteria 映射仍由 subset 报错（先于指标条件）
    assert _val_err(lambda: res.filter_grid("bogus", criteria={})) == "subset 至少需要一个轴条件"
    # criteria 非映射由 subset 的 merged.update 报字典更新格式错（subset 原口径）
    with pytest.raises(ValueError):
        res.filter_grid(MetricWhere("lmkd_kills", ">=", 1), criteria=[MIN_ADJ])


# ---------------------------------------------------------------------------
# 走查 FG：None / bool 指标与未知指标
# ---------------------------------------------------------------------------


def test_metric_filter_none_bool_and_unknown_metric():
    """走查 FG：None 取值只认 == / !=；bool 指标只认 bool 阈值；未知指标报 values() 同文案。"""
    res = _cp_scan()

    # None 取值：== / != 可用，大小比较报错（point0 first_under_min_step 为 None）
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere("first_under_min_step", ">=", 1)))
        == "指标 'first_under_min_step' 在该点为 None，只支持 == / !=，不能用 '>='"
    )
    assert _cp_params(res.filter_grid(MetricWhere("first_under_min_step", "==", None))) == [(800, 0)]
    assert len(res.filter_grid(MetricWhere("first_under_min_step", "!=", None))) == 3

    # lmkd=None 的 1 点基线：min=0 → 全程没有缺口，first_under_min_step 恒 None、kills 0
    plain = _run({PROTECT: [True]}, link=GlobalLinkConfig(min_kb=0, low_kb=0))
    assert len(plain) == 1
    assert plain.values("first_under_min_step") == [None]
    assert plain.values("lmkd_kills") == [0]
    assert plain.values("lmkd_blocked_steps") == [0]
    assert plain.values("protect_low") == [True]
    kept = plain.filter_grid(MetricWhere("first_under_min_step", "==", None))
    assert kept is not plain
    assert kept.points == plain.points
    assert kept.axis_values == plain.axis_values
    assert (
        _val_err(lambda: plain.filter_grid(MetricWhere("first_under_min_step", "!=", None)))
        == "按指标条件 first_under_min_step != None 过滤后没有任何点（当前子网格共 1 个点）"
    )
    assert (
        _val_err(lambda: plain.filter_grid(MetricWhere("lmkd_kills", "==", 1)))
        == "按指标条件 lmkd_kills == 1 过滤后没有任何点（当前子网格共 1 个点）"
    )
    assert len(plain.filter_grid(MetricWhere("lmkd_kills", "==", 0))) == 1
    assert (
        _val_err(lambda: plain.filter_grid(MetricWhere("lmkd_kills", "!=", 0)))
        == "按指标条件 lmkd_kills != 0 过滤后没有任何点（当前子网格共 1 个点）"
    )

    # bool 指标 protect_low：True / False 两档网格
    b = _run({PROTECT: [True, False]})
    assert b.values("protect_low") == [True, False]
    b_true = b.filter_grid(MetricWhere("protect_low", "==", True))
    assert len(b_true) == 1
    assert b_true.points[0].params[PROTECT] is True
    assert b_true.axis_values == {PROTECT: (True,)}
    b_false = b.filter_grid(MetricWhere("protect_low", "!=", True))
    assert len(b_false) == 1
    assert b_false.points[0].params[PROTECT] is False
    assert b_false.axis_values == {PROTECT: (False,)}
    assert (
        _val_err(lambda: b.filter_grid(MetricWhere("protect_low", "==", 1)))
        == "指标 'protect_low' 的取值 True 是 bool，不能与 1 比较"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere("lmkd_kills", "==", True)))
        == "指标 'lmkd_kills' 的阈值 True 是 bool，但取值 2 不是 bool"
    )
    assert (
        _val_err(lambda: MetricWhere("protect_low", ">=", True))
        == "bool 阈值 True 只支持 == / !=（指标 'protect_low' 用了 '>='）"
    )

    # 未知指标：沿用 metric_value 的文案
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere("no_such_metric", ">=", 1)))
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    # 明细字段不是标量指标（不进 summary）
    for literal in ("lmkd_killed_pids", "lmkd_blocked_reason_counts", "lmkd_kill_records"):
        assert (
            _val_err(lambda literal=literal: res.filter_grid(MetricWhere(literal, ">=", 0)))
            == f"未知指标 {literal!r}（可用扁平化 summary 字段、first_under_min_step）"
        )


# ---------------------------------------------------------------------------
# 走查 FH：pure 层函数（MetricWhere / normalize_where / describe_where / metric_matches /
# filter_by_metrics / narrow_axis_values）
# ---------------------------------------------------------------------------


def test_metric_filter_pure_functions():
    """走查 FH：pure 层构造校验 / 6 运算符 / None·bool·NaN·类型不可比较 / 短路 / 生成器 / 收窄。"""
    # ---- MetricWhere 构造 ----
    cond = MetricWhere("k", ">=", 3)
    with pytest.raises(FrozenInstanceError):
        cond.op = "=="  # type: ignore[misc]
    assert cond == MetricWhere("k", ">=", 3)
    assert MetricWhere("k", "==", None).value is None
    assert MetricWhere("k", "!=", None).value is None
    assert MetricWhere("k", "==", True).value is True
    assert MetricWhere("k", ">", float("inf")).value == float("inf")
    assert _val_err(lambda: MetricWhere("", ">=", 1)) == "指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricWhere(b"k", ">=", 1)) == "指标名必须是非空字符串，得到 b'k'"
    assert _val_err(lambda: MetricWhere(5, ">=", 1)) == "指标名必须是非空字符串，得到 5"
    assert (
        _val_err(lambda: MetricWhere("k", "bogus", 1))
        == "未知比较运算符 'bogus'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert (
        _val_err(lambda: MetricWhere("k", ">=", None))
        == "比较运算符 '>=' 需要非 None 阈值（指标 'k' 得到 None）"
    )
    assert (
        _val_err(lambda: MetricWhere("k", ">=", float("nan")))
        == "指标条件 'k' 的阈值不能是 NaN"
    )
    assert (
        _val_err(lambda: MetricWhere("k", "==", float("nan")))
        == "指标条件 'k' 的阈值不能是 NaN"
    )

    # ---- normalize_where ----
    assert normalize_where(None) == ()
    assert normalize_where([]) == ()
    assert normalize_where(()) == ()
    assert normalize_where(iter([])) == ()
    assert normalize_where(cond) == (cond,)
    assert normalize_where({"metric": "k", "op": ">=", "value": 3}) == (cond,)
    assert normalize_where(("k", ">=", 3)) == (cond,)
    assert normalize_where(["k", ">=", 3]) == (cond,)
    triple_three = (
        MetricWhere("k", ">=", 1),
        MetricWhere("k", "<", 5),
        MetricWhere("k", "!=", 4),
    )
    assert normalize_where(triple_three) == triple_three
    assert normalize_where(
        [
            MetricWhere("k", ">=", 1),
            ("k", "<", 5),
            {"metric": "k", "op": "!=", "value": 4},
        ]
    ) == triple_three
    assert normalize_where(
        [("a", ">=", 1), ("b", "<", 2), ("c", "==", 3)]
    ) == (
        MetricWhere("a", ">=", 1),
        MetricWhere("b", "<", 2),
        MetricWhere("c", "==", 3),
    )
    assert normalize_where(x for x in [cond, ("k", "<", 5)]) == (cond, MetricWhere("k", "<", 5))
    assert normalize_where([cond]) == (cond,)
    # 幂等
    mixed = normalize_where([cond, ("k", "<", 5)])
    assert normalize_where(mixed) == mixed
    bad_where_msg = (
        '指标条件 \'x\' 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    assert _val_err(lambda: normalize_where("x")) == bad_where_msg
    assert (
        _val_err(lambda: normalize_where(b"x"))
        == '指标条件 b\'x\' 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    assert (
        _val_err(lambda: normalize_where(5))
        == '指标条件 5 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    assert (
        _val_err(lambda: normalize_where({"metric": "k", "op": ">="}))
        == "指标条件映射需要且只包含 metric / op / value 三个键，得到 ['metric', 'op']"
    )
    assert (
        _val_err(lambda: normalize_where({"metric": "k", "op": ">=", "value": 1, "x": 0}))
        == "指标条件映射需要且只包含 metric / op / value 三个键，得到 ['metric', 'op', 'value', 'x']"
    )
    assert (
        _val_err(lambda: normalize_where(("k", ">=")))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 ('k', '>=')"
    )
    assert (
        _val_err(lambda: normalize_where((1, ">=", 2)))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 (1, '>=', 2)"
    )
    assert (
        _val_err(lambda: normalize_where([1]))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 [1]"
    )
    assert (
        _val_err(lambda: normalize_where([cond, 5]))
        == '指标条件 5 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    # 生成器里坏元素
    assert (
        _val_err(lambda: normalize_where(x for x in [5]))
        == '指标条件 5 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )

    # ---- describe_where ----
    assert describe_where(()) == "（空）"
    assert describe_where((MetricWhere("lmkd_kills", ">=", 2),)) == "lmkd_kills >= 2"
    assert (
        describe_where(
            (MetricWhere("lmkd_kills", ">=", 2), MetricWhere("lmkd_blocked_steps", "<", 3))
        )
        == "lmkd_kills >= 2 且 lmkd_blocked_steps < 3"
    )
    assert describe_where((MetricWhere("s", "==", "x"),)) == "s == 'x'"
    assert (
        describe_where((MetricWhere("first_under_min_step", "==", None),))
        == "first_under_min_step == None"
    )
    assert describe_where((MetricWhere("protect_low", "==", True),)) == "protect_low == True"

    # ---- metric_matches：6 个运算符 ----
    assert metric_matches(5, MetricWhere("k", ">=", 3)) is True
    assert metric_matches(3, MetricWhere("k", ">=", 3)) is True
    assert metric_matches(2, MetricWhere("k", ">=", 3)) is False
    assert metric_matches(3.0, MetricWhere("k", ">=", 3)) is True
    assert metric_matches(5, MetricWhere("k", "==", 5)) is True
    assert metric_matches(5, MetricWhere("k", "!=", 5)) is False
    assert metric_matches(5, MetricWhere("k", "<", 5)) is False
    assert metric_matches(5, MetricWhere("k", "<=", 5)) is True
    assert metric_matches(5, MetricWhere("k", ">", 3)) is True
    assert metric_matches(5, MetricWhere("k", ">", 5)) is False
    assert metric_matches(0.5, MetricWhere("k", "==", 0.5)) is True
    assert metric_matches("a", MetricWhere("s", "<", "b")) is True
    assert metric_matches("b", MetricWhere("s", "<", "b")) is False
    assert metric_matches(5, MetricWhere("k", "==", "a")) is False

    # None
    assert metric_matches(None, MetricWhere("k", "==", None)) is True
    assert metric_matches(None, MetricWhere("k", "!=", None)) is False
    assert metric_matches(None, MetricWhere("k", "==", 1)) is False
    assert metric_matches(None, MetricWhere("k", "!=", 1)) is True
    assert metric_matches(1, MetricWhere("k", "==", None)) is False
    assert metric_matches(1, MetricWhere("k", "!=", None)) is True
    assert (
        _val_err(lambda: metric_matches(None, MetricWhere("k", ">=", 1)))
        == "指标 'k' 在该点为 None，只支持 == / !=，不能用 '>='"
    )

    # bool
    assert metric_matches(True, MetricWhere("flag", "==", True)) is True
    assert metric_matches(False, MetricWhere("flag", "==", True)) is False
    assert metric_matches(False, MetricWhere("flag", "!=", True)) is True
    assert metric_matches(None, MetricWhere("flag", "==", True)) is False
    assert (
        _val_err(lambda: metric_matches(True, MetricWhere("k", "==", 1)))
        == "指标 'k' 的取值 True 是 bool，不能与 1 比较"
    )
    assert (
        _val_err(lambda: metric_matches(2, MetricWhere("k", "==", True)))
        == "指标 'k' 的阈值 True 是 bool，但取值 2 不是 bool"
    )
    assert (
        _val_err(lambda: metric_matches(False, MetricWhere("k", "!=", 0)))
        == "指标 'k' 的取值 False 是 bool，不能与 0 比较"
    )

    # 类型不可比较 / NaN / inf
    assert (
        _val_err(lambda: metric_matches(5, MetricWhere("k", ">=", "a")))
        == "指标 'k' 的取值 5 与阈值 'a' 无法比较（>=）"
    )
    assert (
        _val_err(lambda: metric_matches("a", MetricWhere("k", "<", 5)))
        == "指标 'k' 的取值 'a' 与阈值 5 无法比较（<）"
    )
    nan = float("nan")
    assert metric_matches(nan, MetricWhere("k", "==", 1)) is False
    assert metric_matches(nan, MetricWhere("k", "!=", 1)) is True
    assert metric_matches(nan, MetricWhere("k", "<", 1)) is False
    assert metric_matches(nan, MetricWhere("k", "<=", 1)) is False
    assert metric_matches(nan, MetricWhere("k", ">", 1)) is False
    assert metric_matches(nan, MetricWhere("k", ">=", 1)) is False
    assert metric_matches(5, MetricWhere("k", ">", float("inf"))) is False
    assert metric_matches(5, MetricWhere("k", "<", float("inf"))) is True

    # ---- filter_by_metrics：短路 / 保序复用 / 生成器 / 空条件 ----
    pts = [
        SimpleNamespace(params={"a": 1}, summary={"k": 3, "n": 2}),
        SimpleNamespace(params={"a": 2}, summary={"k": 0, "n": 5}),
        SimpleNamespace(params={"a": 3}, summary={"k": 1, "n": 0}),
    ]
    calls = []

    def getter(pt, name):
        calls.append((pt.params["a"], name))
        return pt.summary[name]

    kept = filter_by_metrics(pts, [("k", ">=", 1)], metric_getter=getter)
    assert kept == (pts[0], pts[2])
    assert isinstance(kept, tuple)
    assert kept[0] is pts[0] and kept[1] is pts[2]
    assert calls == [(1, "k"), (2, "k"), (3, "k")]

    # 短路：第一条不满足的点不再求第二条
    calls.clear()
    kept = filter_by_metrics(pts, [("k", ">=", 1), ("n", ">", 0)], metric_getter=getter)
    assert kept == (pts[0],)
    assert calls == [(1, "k"), (1, "n"), (2, "k"), (3, "k"), (3, "n")]

    # 空条件：全部保留且不求值
    calls.clear()
    assert filter_by_metrics(pts, None, metric_getter=getter) == tuple(pts)
    assert filter_by_metrics(pts, [], metric_getter=getter) == tuple(pts)
    assert filter_by_metrics(pts, (), metric_getter=getter) == tuple(pts)
    assert calls == []

    # 生成器入参 / 空点集 / 未知指标由 getter 抛错
    assert filter_by_metrics(
        (p for p in pts), MetricWhere("k", "==", 1), metric_getter=getter
    ) == (pts[2],)
    assert filter_by_metrics([], MetricWhere("k", ">=", 0), metric_getter=getter) == ()
    with pytest.raises(KeyError):
        filter_by_metrics(pts, MetricWhere("bogus", ">=", 0), metric_getter=getter)

    # ---- narrow_axis_values ----
    axis_values = {"a": (1, 2, 3), "b": (10, 20)}
    p1 = SimpleNamespace(params={"a": 3, "b": 10})
    p2 = SimpleNamespace(params={"a": 1, "b": 20})
    narrowed = narrow_axis_values(("a", "b"), axis_values, [p1, p2])
    assert narrowed == {"a": (1, 3), "b": (10, 20)}
    # 按原 axis_values 顺序（不是出现顺序）
    assert list(narrowed["a"]) == [1, 3]
    assert list(narrowed.keys()) == ["a", "b"]
    assert narrow_axis_values(("a", "b"), axis_values, [p1]) == {"a": (3,), "b": (10,)}
    assert narrow_axis_values(("a", "b"), axis_values, []) == {"a": (), "b": ()}
    # 不改入参
    assert axis_values == {"a": (1, 2, 3), "b": (10, 20)}
    assert narrowed is not axis_values


# ---------------------------------------------------------------------------
# 走查 FI：代价-收益报告（DI 3 行）上的行级指标过滤
# ---------------------------------------------------------------------------


def test_metric_filter_cost_benefit_report():
    """走查 FI：DI 3 行报告 —— 按指标过滤行、轴元组属性收窄、grid 1:1 复用、子报告视图、叠加 slice_grid、报错。"""
    rep = _ct_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.grid.values("under_min_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]
    assert [r.lmkd_blocked_no_victim for r in rep.rows] == [0, 0, 0]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert [r.lmkd_kills for r in rep.rows] == [2, 2, 1]

    # 按 lmkd_kills >= 2 过滤：留 timeout 0 / 1000 两行
    r1 = rep.filter_grid(MetricWhere("lmkd_kills", ">=", 2))
    assert r1 is not rep
    assert len(r1) == 2
    assert [r.lmkd_kill_timeout_ms for r in r1.rows] == [0, 1000]
    assert [r.lmkd_kills for r in r1.rows] == [2, 2]
    assert [r.lmkd_blocked_steps for r in r1.rows] == [0, 2]
    assert r1.rows[0] is rep.rows[0] and r1.rows[1] is rep.rows[1]
    assert r1.grid is not rep.grid
    assert len(r1.grid.points) == 2
    assert r1.grid.points[0] is rep.grid.points[0] and r1.grid.points[1] is rep.grid.points[1]
    assert r1.lmkd_kill_timeout_ms == (0, 1000)
    assert r1.low_kb == (500,) and r1.protect_low == (True,)
    assert r1.axis_names == rep.axis_names
    assert r1.grid.axis_values[LOW] == (500,)
    assert r1.grid.axis_values[PROTECT] == (True,)
    assert r1.grid.axis_values[TIMEOUT] == (0, 1000)
    assert r1.grid.values("lmkd_kills") == [2, 2]
    assert r1.grid.values("lmkd_blocked_steps") == [0, 2]

    # 其它行摘要指标：lmkd_blocked_kill_timeout >= 3 → 只剩 timeout 2000 行
    r2 = rep.filter_grid(("lmkd_blocked_kill_timeout", ">=", 3))
    assert len(r2) == 1
    assert r2.rows[0] is rep.rows[2]
    assert r2.lmkd_kill_timeout_ms == (2000,)
    assert [r.lmkd_kills for r in r2.rows] == [1]
    assert [r.lmkd_blocked_steps for r in r2.rows] == [3]
    assert [r.lmkd_blocked_kill_timeout for r in r2.rows] == [3]
    assert [r.lmkd_blocked_no_victim for r in r2.rows] == [0]
    assert r2.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2000,)}
    # 子报告上的视图照常可用
    pids = r2.kills_by_pid()
    assert list(pids.keys()) == [101]
    assert pids[101]["kills"] == 1 and pids[101]["ts_ms"] == (0,)
    assert r2.blocked_reasons() == {
        "kill_timeout": {"reason": "kill_timeout", "steps": 3, "points": 1, "max_per_point": 3, "share": 1.0}
    }
    assert r2.kill_timeline() == [
        {"ts_ms": 0, "kills": 1, "freed_kb_total": 100, "pids": (101,), "points": 1}
    ]
    assert json.loads(r2.export("kill_timeline"))[0]["pids"] == [101]
    assert r2.export_blocked_reason_pivot([TIMEOUT], fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,2000,3\n"
    )

    # under_min_steps >= 2 → timeout 1000 / 2000 两行（等价于 blocked_steps 同口径）
    r_under = rep.filter_grid(MetricWhere("under_min_steps", ">=", 2))
    assert [r.lmkd_kill_timeout_ms for r in r_under.rows] == [1000, 2000]
    assert r_under.lmkd_kill_timeout_ms == (1000, 2000)
    assert r_under.grid.values("under_min_steps") == [2, 3]

    # 叠加 slice_grid 行条件：lmkd_kill_timeout_ms=1000 子报告 1 行，再按 blocked_steps >= 2 过滤
    sub = rep.slice_grid(lmkd_kill_timeout_ms=[0, 1000])
    assert len(sub) == 2
    sub_f = sub.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 2))
    assert len(sub_f) == 1
    assert sub_f.rows[0] is rep.rows[1]
    assert sub_f.lmkd_kill_timeout_ms == (1000,)
    assert sub_f.grid.values("lmkd_blocked_steps") == [2]
    # 关键字参数形式
    sub_kw = rep.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 2), lmkd_kill_timeout_ms=1000)
    assert sub_kw.rows == sub_f.rows
    assert sub_kw.lmkd_kill_timeout_ms == (1000,)
    assert sub_kw.grid.axis_values == sub_f.grid.axis_values
    # criteria 映射 + where
    sub_map = rep.filter_grid(MetricWhere("lmkd_kills", ">=", 1), criteria={"lmkd_kill_timeout_ms": [0, 2000]})
    assert [r.lmkd_kill_timeout_ms for r in sub_map.rows] == [0, 2000]
    assert sub_map.lmkd_kill_timeout_ms == (0, 2000)
    assert sub_map.grid.values("lmkd_kills") == [2, 1]

    # 只给行条件（where 缺省 / 空序列）等价于 slice_grid
    ref = rep.slice_grid(lmkd_kill_timeout_ms=[0, 2000])
    for only in (
        rep.filter_grid(criteria={"lmkd_kill_timeout_ms": [0, 2000]}),
        rep.filter_grid(where=[], lmkd_kill_timeout_ms=[0, 2000]),
        rep.filter_grid(where=None, lmkd_kill_timeout_ms=(0, 2000)),
    ):
        assert only is not rep and only is not ref
        assert only.rows == ref.rows
        assert only.lmkd_kill_timeout_ms == ref.lmkd_kill_timeout_ms == (0, 2000)
        assert only.grid.points == ref.grid.points
        assert only.grid.axis_values == ref.grid.axis_values
        assert [r.lmkd_kills for r in only.rows] == [2, 1]

    # 链式：先筛掉 timeout 0，再按 blocked_steps >= 2 → 留 timeout 1000 与 2000
    chained = rep.filter_grid(MetricWhere("lmkd_kills", ">=", 1)).filter_grid(
        MetricWhere("lmkd_blocked_steps", ">=", 2)
    )
    assert [r.lmkd_kill_timeout_ms for r in chained.rows] == [1000, 2000]
    assert chained.lmkd_kill_timeout_ms == (1000, 2000)
    both = rep.filter_grid(
        [MetricWhere("lmkd_kills", ">=", 1), MetricWhere("lmkd_blocked_steps", ">=", 2)]
    )
    assert both.rows == chained.rows
    assert both.grid.axis_values == chained.grid.axis_values

    # 空结果 / 未知指标 / first_under_min_step 不在行摘要 / 行条件先于指标条件校验
    assert (
        _val_err(lambda: rep.filter_grid(MetricWhere("lmkd_kills", ">=", 9)))
        == "按指标条件 lmkd_kills >= 9 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricWhere("lmkd_kills", ">=", 2), lmkd_kill_timeout_ms=2000
            )
        )
        == "按指标条件 lmkd_kills >= 2 过滤后没有任何行（当前子报告共 1 行）"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricWhere("bogus", ">=", 1)))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricWhere("first_under_min_step", "==", 1)))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                [MetricWhere("lmkd_kills", ">=", 1), MetricWhere("nope", "==", 0)]
            )
        )
        == "未知的 MemcgGlobalCostBenefitRow 指标 'nope'"
    )
    row_axis_err = _val_err(lambda: rep.filter_grid("bogus", lmkd_kill_timeout_ms=999))
    assert "999" in row_axis_err and "不在本网格里" in row_axis_err
    assert (
        _val_err(lambda: rep.filter_grid("bogus", lmkd_kill_timeout_ms=1000))
        == '指标条件 \'bogus\' 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    row_field_err = _val_err(lambda: rep.filter_grid("bogus", criteria={"bogus_field": 1}))
    assert row_field_err.startswith("未知的行字段 'bogus_field'（可用: ")

    # lmkd=None 基线报告（1 行）：kills 恒 0，== 0 保留、>= 1 空
    plain = _plain_report()
    assert len(plain) == 1
    assert plain.grid.values("lmkd_kills") == [0]
    p_kept = plain.filter_grid(MetricWhere("lmkd_kills", "==", 0))
    assert p_kept is not plain
    assert p_kept.rows == plain.rows
    assert p_kept.grid.axis_values == plain.grid.axis_values
    assert (
        _val_err(lambda: plain.filter_grid(MetricWhere("lmkd_kills", ">=", 1)))
        == "按指标条件 lmkd_kills >= 1 过滤后没有任何行（当前子报告共 1 行）"
    )

    # 原报告不被修改
    assert len(rep) == 3
    assert [r.lmkd_kills for r in rep.rows] == [2, 2, 1]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert len(rep.grid.points) == 3


# ---------------------------------------------------------------------------
# 走查 FJ：无任何条件 / where 非法写法 / 报错后原结果不变
# ---------------------------------------------------------------------------


def test_metric_filter_validation_and_no_conditions():
    """走查 FJ：filter_grid 双空报错、where 多种非法写法、报错不修改原结果。"""
    res = _cp_scan()
    rep = _ct_report()

    msg = "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    assert _val_err(lambda: res.filter_grid()) == msg
    assert _val_err(lambda: res.filter_grid(None)) == msg
    assert _val_err(lambda: res.filter_grid([])) == msg
    assert _val_err(lambda: res.filter_grid(())) == msg
    assert _val_err(lambda: res.filter_grid(iter([]))) == msg
    assert _val_err(lambda: res.filter_grid(criteria=None)) == msg
    assert _val_err(lambda: rep.filter_grid()) == msg
    assert _val_err(lambda: rep.filter_grid(None)) == msg
    assert _val_err(lambda: rep.filter_grid([])) == msg

    bad_msg = (
        '指标条件 \'x\' 不支持（支持 MetricWhere(metric, op, value)、三元组 '
        '(metric, op, value) 或 {"metric", "op", "value"} 映射）'
    )
    assert _val_err(lambda: res.filter_grid("x")) == bad_msg
    assert _val_err(lambda: rep.filter_grid("x")) == bad_msg
    assert (
        _val_err(lambda: res.filter_grid({"metric": "lmkd_kills", "op": ">="}))
        == "指标条件映射需要且只包含 metric / op / value 三个键，得到 ['metric', 'op']"
    )
    assert (
        _val_err(lambda: res.filter_grid(("lmkd_kills", ">=")))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 ('lmkd_kills', '>=')"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere("lmkd_kills", "~=", 1)))
        == "未知比较运算符 '~='（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert (
        _val_err(lambda: res.filter_grid(("lmkd_kills", ">=", None)))
        == "比较运算符 '>=' 需要非 None 阈值（指标 'lmkd_kills' 得到 None）"
    )
    # lmkd_kills 是 int 指标：与字符串阈值比大小报无法比较
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere("lmkd_kills", ">=", "a")))
        == "指标 'lmkd_kills' 的取值 2 与阈值 'a' 无法比较（>=）"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricWhere("lmkd_kills", ">=", "a")))
        == "指标 'lmkd_kills' 的取值 2 与阈值 'a' 无法比较（>=）"
    )

    # 连续报错后原结果 / 原报告不变
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert len(rep) == 3
    assert [r.lmkd_kills for r in rep.rows] == [2, 2, 1]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
