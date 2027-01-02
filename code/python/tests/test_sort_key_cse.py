"""排序键求值上下文 `SortKeyContext`（跨列 / 跨调用 CSE；7.69；knowledge/04 第 4.54 节）。

7.68 报告 §6 遗留第 2 条前半「排序键跨列 CSE」在 7.69 补上：

- `memcg_global_filter.SortKeyContext(points, *, metric_getter, axis_getter=None)`：构造时把 `points` 一次转成元组，
  之后反复 `values(key)` 与 `sort_key_values(points, key, ...)` 结果 / 报错逐位一致，但复用两样东西 ——
  **共享聚合表**（`_collect_arith_aggregates` 后序收集，已在 `_aggregates` 的聚合节点跳过，缺的经 `_compute_aggregate_values(...,
  aggregates)` 增量求值；`_compute_aggregate_values` 新增末尾可选参数 `aggregates`）与**整列缓存**（按归一后的 `str` 指标名 /
  折叠节点缓存元组，重复或折叠等价的键返回同一个元组对象 `is`；数值常量与折成常量的节点不缓存）；
  只读属性 `points` 与四个累计计数器 `aggregates_computed / aggregate_reused / columns_computed / column_reused`；
- `sort_key_columns(points, keys, *, metric_getter, axis_getter=None)`：多条排序键共用一个上下文的便捷入口；
- `whatif_query` 多列入口 `rows`（含节点路径）/ `pareto`（非全指标名分支）/ `score`（非全指标名分支）的节点列共用一个
  `SortKeyContext`（`_metric_column` 新增末尾可选参数 `context`，节点列改走 `context.values(key)`）；指标名与数值常量分支不看
  `context`（旧文案与取值口径逐字不变）；单列入口 `values / marginal / pivot*` 与 `rank_points* / top_points* / best_point` 不变；
- 跨调用复用由调用方持有同一个 `SortKeyContext`（或 `sort_key_columns`）完成，六个结果类方法保持无状态、不跨调用持有缓存。

走查 KX ~ LB（对应 knowledge/04 4.54.1）。
"""
from types import SimpleNamespace

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfResult, run_grid
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from sysperf.memcg_global_filter import (
    MetricAggregate,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricGroupAggregate,
    MetricNeg,
    SortKeyContext,
    sort_key_columns,
    sort_key_values,
)
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.whatif_query import pareto, rows, score

SOME = "backpressure.some_threshold"
BG_HIGH = "group.bg.high_kb"


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _type_err(fn) -> str:
    try:
        fn()
    except TypeError as exc:
        return str(exc)
    raise AssertionError("expected TypeError")


def _ids(items) -> tuple:
    return tuple(id(p) for p in items)


def _names(points) -> list:
    return [p.name for p in points]


def _close(actual, expected, tol: float = 1e-9) -> bool:
    return abs(float(actual) - float(expected)) <= tol


def _close_seq(actual, expected, tol: float = 1e-9) -> bool:
    if len(actual) != len(expected):
        return False
    for a, b in zip(actual, expected):
        if isinstance(b, tuple):
            if not _close_seq(a, b, tol):
                return False
        elif not _close(a, b, tol):
            return False
    return True


# ---------------------------------------------------------------------------
# 合成点表与助手（与 test_whatif_query_expr / test_filter_sort_key 同口径）
# ---------------------------------------------------------------------------


def _nested_points():
    """合成 6 点表：g = X(a / b / e)、Y(c / d / f)；h = 1(a / c / e / f)、2(b / d)。

    kills [4, 8, 10, 9, 6, 3]、reclaimed [3, 2, 4, 1, 2, 5]、steps [2, 4, 2, 4, 2, 4]、free [10, 3, 5, 8, 6, 9]。
    """
    rows = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 4, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8, "reclaimed": 2, "steps": 4, "free": 3}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 10, "reclaimed": 4, "steps": 2, "free": 5}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 9, "reclaimed": 1, "steps": 4, "free": 8}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 6, "reclaimed": 2, "steps": 2, "free": 6}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 3, "reclaimed": 5, "steps": 4, "free": 9}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _multi_edge_points():
    """含 None / bool / 字符串 / NaN 的 6 点表：("A",1) kills [2,4]；("A",2) kills 全 None；("B",1) kills [7,None]。"""
    rows = [
        ("ok1", {"g": "A", "h": 1}, {"kills": 2, "nil": None, "flag": True, "text": "x", "nan": float("nan"), "zero": 0}),
        ("ok2", {"g": "A", "h": 1}, {"kills": 4, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("nil1", {"g": "A", "h": 2}, {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("nil2", {"g": "A", "h": 2}, {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("one1", {"g": "B", "h": 1}, {"kills": 7, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("one2", {"g": "B", "h": 1}, {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _flat_axis_points():
    """无 params、轴取值放在 summary 上的 5 点表（测试自定义 axis_getter）。"""
    rows = [
        ("p1", "X", 1, 5),
        ("p2", "X", 1, 7),
        ("p3", "X", 2, 4),
        ("p4", "Y", 1, 9),
        ("p5", "Y", 1, 3),
    ]
    return [SimpleNamespace(name=n, summary={"g": g, "h": h, "kills": k}) for n, g, h, k in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _synth_axis(point, name):
    return point.summary[name]


def _counter_getter():
    """计数 getter：返回 (calls, getter)，calls 记录每次取数的指标名（按调用顺序）。"""
    calls = []

    def getter(point, metric):
        calls.append(metric)
        return _synth_getter(point, metric)

    return calls, getter


def _ref_min_score(columns, weights, tol: int = 6):
    """按 score 定义手算参考值（全是 minimize 方向）：norm = (x − min) / (max − min)，总分 round(Σ w × norm, 6)。"""
    norms = []
    for col in columns:
        lo = min(col)
        hi = max(col)
        span = hi - lo
        norms.append([0.0 if span <= 0 else (x - lo) / span for x in col])
    out = []
    for index in range(len(columns[0])):
        total = 0.0
        for position, weight in enumerate(weights):
            total += weight * norms[position][index]
        out.append(round(total, tol))
    return out


# ---------------------------------------------------------------------------
# 真实网格夹具（与 test_whatif_query_expr / test_filter_sort_key 同口径）
# ---------------------------------------------------------------------------


def _lmkd_base_config() -> SimConfig:
    return SimConfig(
        mem_total_kb=40_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        lmkd=LmkdConfig(kill_timeout_ms=0, medium_adj=800, critical_adj=0),
        swap_total_kb=0,
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=40.0, full_threshold=10.0, target_margin_kb=200
        ),
    )


def _lmkd_factory():
    return [
        SimProcess(
            "com.example.cached", 100, 900, anon_kb=0, file_kb=1000, state=CACHED
        )
    ]


LMKD_STEPS = [(0, 350), (1_000, 350)]
LMKD_AXES = {
    "backpressure.some_threshold": (40.0, 6.0),
    "ro.lmk.thrashing_limit": (50.0, 300.0),
}


def _walk_d_grid() -> WhatIfResult:
    return run_grid(_lmkd_base_config(), _lmkd_factory, LMKD_STEPS, LMKD_AXES, free_kb=600)


def _m_groups():
    return [MemcgGroupConfig("bg", high_kb=1_000, max_kb=0), MemcgGroupConfig("fg")]


def _m_members():
    return [
        MemcgMember("bg_ui", 101, "bg", 500, anon_kb=300, state=ACTIVE),
        MemcgMember("bg_worker", 102, "bg", 900, anon_kb=400, file_kb=200, state=CACHED),
        MemcgMember("fg_app", 201, "fg", 0, anon_kb=500, state=ACTIVE),
    ]


M_STEPS = [
    (0, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (1_000, [MemcgCharge(102, anon_kb=500), MemcgCharge(201, anon_kb=300)]),
    (2_000, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (3_000, [MemcgCharge(101, anon_kb=400), MemcgCharge(201, anon_kb=100)]),
    (4_000, []),
]


def _m_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _walk_o_grid() -> MemcgWhatIfResult:
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


# ---------------------------------------------------------------------------
# 7.69：排序键求值上下文 SortKeyContext（跨列 / 跨调用 CSE）
# ---------------------------------------------------------------------------


def test_sort_key_cse_pure_layer():
    """走查 KX：纯层 —— SortKeyContext / sort_key_columns 与 sort_key_values 逐位一致、缓存 / 共享聚合 / 计数器 / 常量 / 自定义 axis_getter / 生成器入参 / 报错逐字一致。"""
    pts = _nested_points()
    a, b, c, d, e, f = pts
    G = MetricGroupAggregate("avg_by", "g", "kills")
    diff = MetricBinary("-", "kills", G)
    G_alias = MetricGroupAggregate("avg_by", "g", MetricBinary("*", "kills", 1))
    zero = MetricBinary("-", "kills", "kills")

    col_g = sort_key_values(pts, G, metric_getter=_synth_getter)
    col_diff = sort_key_values(pts, diff, metric_getter=_synth_getter)
    # 钉住两条表达式列：G = [6, 6, 22/3, 22/3, 6, 22/3]；kills − G = [−2, 2, 8/3, 5/3, 0, −13/3]
    assert _close_seq(col_g, [6.0, 6.0, 22 / 3, 22 / 3, 6.0, 22 / 3])
    assert _close_seq(col_diff, [-2.0, 2.0, 8 / 3, 5 / 3, 0.0, -13 / 3])

    # 1) 构造：points 一次转元组；初始计数器全 0
    ctx = SortKeyContext(pts, metric_getter=_synth_getter)
    assert isinstance(ctx.points, tuple) and len(ctx.points) == 6
    assert ctx.points[0] is a and ctx.points[5] is f
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (0, 0, 0, 0)

    # 2) 第一列 G（分组聚合）：求值 1 个聚合节点、缓存 1 列
    out_g = ctx.values(G)
    assert out_g == col_g
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 0, 1, 0)

    # 3) 第二列 diff（共享同一聚合节点 G）：聚合不再重算（aggregates_computed 仍 1、aggregate_reused +1）
    out_diff = ctx.values(diff)
    assert out_diff == col_diff
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 1, 2, 0)

    # 4) 整列缓存：同键（同对象 / 折叠等价的新节点对象）返回同一个元组（is）
    assert ctx.values(G) is out_g
    assert ctx.values(diff) is out_diff
    assert ctx.values(G_alias) is out_g
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 1, 2, 3)

    # 5) 指标名列也进整列缓存：kills；折成指标名的键（kills + 0 → "kills"）复用同一列
    col_kills = ctx.values("kills")
    assert col_kills == (4.0, 8.0, 10.0, 9.0, 6.0, 3.0)
    assert ctx.values("kills") is col_kills
    assert ctx.values(MetricBinary("+", "kills", 0)) is col_kills
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 1, 3, 5)

    # 6) 数值常量（含折成常量的节点）不建缓存、不取数
    assert ctx.values(2) == (2.0,) * 6
    assert ctx.values(3.5) == (3.5,) * 6
    assert ctx.values(zero) == (0.0,) * 6
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 1, 3, 5)

    # 7) 标量函数化简后的节点列：abs(-kills) → abs(kills) 列 [4, 8, 10, 9, 6, 3]
    assert ctx.values(MetricCall("abs", MetricNeg("kills"))) == (4.0, 8.0, 10.0, 9.0, 6.0, 3.0)
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 1, 4, 5)

    # 8) 自定义 axis_getter：无 params 点表（轴放 summary）；g=X 组 16/3、g=Y 组 6.0
    flat = _flat_axis_points()
    flat_g = MetricGroupAggregate("avg_by", "g", "kills")
    fctx = SortKeyContext(flat, metric_getter=_synth_getter, axis_getter=_synth_axis)
    fcol = fctx.values(flat_g)
    assert fcol == sort_key_values(flat, flat_g, metric_getter=_synth_getter, axis_getter=_synth_axis)
    assert _close_seq(fcol, [16 / 3, 16 / 3, 16 / 3, 6.0, 6.0])
    assert _close_seq(
        fctx.values(MetricBinary("-", flat_g, "kills")),
        [1 / 3, -5 / 3, 4 / 3, -3.0, 3.0],
    )
    # 缺 axis_getter 时沿用 sort_key_values 文案
    assert (
        _val_err(lambda: SortKeyContext(flat, metric_getter=_synth_getter).values(flat_g))
        == "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"
    )

    # 9) 生成器入参只遍历一次；sort_key_columns 与 sort_key_values 逐位一致
    gctx = SortKeyContext((p for p in pts), metric_getter=_synth_getter)
    assert gctx.values(G) == col_g
    cols = sort_key_columns(pts, [G, diff, "kills", 2, G_alias], metric_getter=_synth_getter)
    assert len(cols) == 5
    assert cols[0] == col_g and cols[1] == col_diff and cols[4] == col_g
    assert cols[2] == col_kills and cols[3] == (2.0,) * 6
    assert cols[0] is cols[4]
    gcols = sort_key_columns((p for p in pts), [G, diff], metric_getter=_synth_getter)
    assert gcols[0] == col_g and gcols[1] == col_diff
    # 报错顺序同逐键调用（首个非法键先报）
    assert (
        _val_err(lambda: sort_key_columns(pts, [G, "", diff], metric_getter=_synth_getter))
        == "排序键的指标名必须是非空字符串，得到 ''"
    )

    # 10) 报错逐字一致：空串 / 非法类型 / 未知指标 / 节点内 None / 空聚合数值集
    assert _val_err(lambda: ctx.values("")) == _val_err(
        lambda: sort_key_values(pts, "", metric_getter=_synth_getter)
    )
    for bad in (None, True, MetricCompare("kills", ">=", 1), [1, 2], b"kills"):
        assert _val_err(lambda bad=bad: ctx.values(bad)) == _val_err(
            lambda bad=bad: sort_key_values(pts, bad, metric_getter=_synth_getter)
        )
    ctx2 = SortKeyContext(pts, metric_getter=_synth_getter)
    assert _val_err(lambda: ctx2.values("bogus")) == _val_err(
        lambda: sort_key_values(pts, "bogus", metric_getter=_synth_getter)
    )
    edge = _multi_edge_points()
    ectx = SortKeyContext(edge, metric_getter=_synth_getter)
    plus_one = MetricBinary("+", "kills", 1)
    assert _val_err(lambda: ectx.values(plus_one)) == _val_err(
        lambda: sort_key_values(edge, plus_one, metric_getter=_synth_getter)
    )
    assert (
        _val_err(lambda: ectx.values(plus_one)) == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    nil_avg = MetricAggregate("avg", "nil")
    assert _val_err(lambda: ectx.values(nil_avg)) == _val_err(
        lambda: sort_key_values(edge, nil_avg, metric_getter=_synth_getter)
    )
    # 报错不污染计数器：失败的 values 不写入聚合表 / 列缓存
    assert (ectx.aggregates_computed, ectx.columns_computed, ectx.column_reused) == (0, 0, 0)

    # 11) 不改入参、不改节点
    assert [p.name for p in pts] == ["a", "b", "c", "d", "e", "f"]
    assert ctx.values(G) is out_g


def test_sort_key_cse_call_counts():
    """走查 KY：取数次数 —— 逐键 sort_key_values 无 CSE 24 次；同一上下文 / sort_key_columns 只 12 次；纯聚合组合列 0 次取数。"""
    pts = _nested_points()
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "kills")
    diff = MetricBinary("-", "kills", G)

    # 1) 基线：逐键调 sort_key_values 各算各的 —— G 6 次 + diff（聚合 6 + 逐点 6）12 次 + G 6 次 = 24 次取数
    calls, getter = _counter_getter()
    sort_key_values(pts, G, metric_getter=getter)
    sort_key_values(pts, diff, metric_getter=getter)
    sort_key_values(pts, G, metric_getter=getter)
    assert calls.count("kills") == 24 and len(calls) == 24

    # 2) 同一 SortKeyContext：G 6 次 → diff（共享聚合 G，只逐点取 6 次）→ 12 次；再取 G 命中缓存 0 次
    calls, getter = _counter_getter()
    ctx = SortKeyContext(pts, metric_getter=getter)
    col_g = ctx.values(G)
    assert calls.count("kills") == 6 and len(calls) == 6
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 0, 1, 0)
    col_diff = ctx.values(diff)
    assert calls.count("kills") == 12 and len(calls) == 12
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 1, 2, 0)
    assert ctx.values(G) is col_g
    assert calls.count("kills") == 12
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (1, 1, 2, 1)

    # 3) 第二个聚合节点 H 只算一次（再取 6 次 kills）；纯聚合组合列 H + G 两个聚合都命中共享表 → 0 次取数
    col_h = ctx.values(H)
    assert calls.count("kills") == 18
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (2, 1, 3, 1)
    # h=1 → a / c / e / f：kills [4, 10, 6, 3] → 23/4 = 5.75；h=2 → b / d：kills [8, 9] → 8.5
    assert _close_seq(col_h, [5.75, 8.5, 5.75, 8.5, 5.75, 5.75])
    combo = ctx.values(MetricBinary("+", H, G))
    assert calls.count("kills") == 18
    assert (ctx.aggregates_computed, ctx.aggregate_reused, ctx.columns_computed, ctx.column_reused) == (2, 3, 4, 1)
    assert _close_seq(combo, [5.75 + 6.0, 8.5 + 6.0, 5.75 + 22 / 3, 8.5 + 22 / 3, 5.75 + 6.0, 5.75 + 22 / 3])

    # 4) sort_key_columns：三列 [G, diff, G] 共用一个上下文 → 12 次（逐键 24 次）；首尾同一元组对象
    calls, getter = _counter_getter()
    cols = sort_key_columns(pts, [G, diff, G], metric_getter=getter)
    assert calls.count("kills") == 12 and len(calls) == 12
    assert cols[0] is cols[2] and cols[0] is not cols[1]
    assert cols[0] == col_g and cols[1] == col_diff

    # 5) 按轴读值次数也被共享：G（分区 6 + 逐点组键 6）后，diff 逐点只查组值（+6）→ axis_getter 总 18 次（逐键 24 次）
    axis_calls = []

    def axis_counter(point, axis):
        axis_calls.append(axis)
        return point.params[axis]

    calls, getter = _counter_getter()
    actx = SortKeyContext(pts, metric_getter=getter, axis_getter=axis_counter)
    actx.values(G)
    assert len(axis_calls) == 12
    actx.values(diff)
    assert len(axis_calls) == 18
    assert calls.count("kills") == 12


def test_sort_key_cse_on_rows_pareto_score():
    """走查 KZ：多列入口 rows / pareto / score 节点列共用 SortKeyContext —— 取值一致、取数 12 次（无 CSE 18 ~ 24 次）、旧文案不变。"""
    pts = _nested_points()
    a, b, c, d, e, f = pts
    G = MetricGroupAggregate("avg_by", "g", "kills")
    diff = MetricBinary("-", "kills", G)
    G_alias = MetricGroupAggregate("avg_by", "g", MetricBinary("*", "kills", 1))
    col_g = sort_key_values(pts, G, metric_getter=_synth_getter)
    col_diff = sort_key_values(pts, diff, metric_getter=_synth_getter)

    # 1) rows：三列 [G, diff, G] 只取 kills 12 次（G 聚合 6 + diff 逐点 6；逐列无 CSE 是 6 + 12 + 6 = 24 次）
    calls, getter = _counter_getter()
    r = rows(pts, [G, diff, G], metric_value=getter)
    assert calls.count("kills") == 12 and len(calls) == 12
    assert len(r) == 6
    assert r[0]["n"] == 0 and r[0]["g"] == "X" and r[0]["h"] == 1
    assert "avg_by(g, kills)" in r[0] and "(kills - avg_by(g, kills))" in r[0]
    assert _close_seq([row["avg_by(g, kills)"] for row in r], col_g)
    assert _close_seq([row["(kills - avg_by(g, kills))"] for row in r], col_diff)
    assert r[0]["avg_by(g, kills)"] == 6.0 and r[0]["(kills - avg_by(g, kills))"] == -2.0
    # 同名后写覆盖：G 与折叠等价节点 G_alias 同列同名、值一致
    r_alias = rows(pts, [G, G_alias], metric_value=_synth_getter)
    r_single = rows(pts, [G], metric_value=_synth_getter)
    assert _close_seq([row["avg_by(g, kills)"] for row in r_alias], col_g)
    assert [row["avg_by(g, kills)"] for row in r_alias] == [row["avg_by(g, kills)"] for row in r_single]
    # 指标名列 + 节点列混排：指标名列逐点原值（不走上下文）、节点列 6 次取数 → 合计 12 次
    calls, getter = _counter_getter()
    rm = rows(pts, ["kills", G], metric_value=getter)
    assert calls.count("kills") == 12
    assert [row["kills"] for row in rm] == [4, 8, 10, 9, 6, 3]
    assert _close_seq([row["avg_by(g, kills)"] for row in rm], col_g)

    # 2) pareto：[G, diff] 只取 12 次（无 CSE 6 + 12 = 18 次）；重复节点列同样结果
    calls, getter = _counter_getter()
    front = pareto(pts, [G, diff], metric_value=getter)
    assert front == [a, f]
    assert calls.count("kills") == 12 and len(calls) == 12
    assert pareto(pts, [G, G_alias, diff], metric_value=_synth_getter) == [a, f]
    assert pareto(pts, ["kills", G], metric_value=_synth_getter) == [a, f]

    # 3) score：weights 两个节点只取 12 次（无 CSE 18 次）；得分 = 按列定义手算的参考值、顺序为稳定升序
    calls, getter = _counter_getter()
    sc = score(pts, {G: 0.4, diff: 0.6}, metric_value=getter)
    assert calls.count("kills") == 12 and len(calls) == 12
    expected = _ref_min_score([col_g, col_diff], [0.4, 0.6])
    order = sorted(range(6), key=lambda i: (expected[i], i))
    assert _names([p for p, _v in sc]) == [pts[i].name for i in order]
    assert _close_seq([v for _p, v in sc], [expected[i] for i in order], 1e-9)
    # 单节点权重：与 7.66 已知结果一致（a / b / e 0.0、c / d / f 1.0）
    single = score(pts, {G: 1.0}, metric_value=_synth_getter)
    assert _names([p for p, _v in single]) == ["a", "b", "e", "c", "d", "f"]
    assert _close_seq([v for _p, v in single], [0.0, 0.0, 0.0, 1.0, 1.0, 1.0], 1e-6)

    # 4) 报错逐字不变：未知指标 / 指标名 None 旧文案 / 表达式内 None 算术文案 / maximize 越界
    assert _val_err(lambda: rows(pts, [G, "bogus"], metric_value=_synth_getter)) == "未知指标 'bogus'"
    assert (
        _val_err(lambda: rows(pts, [G, "first_kill_step"], metric_value=_synth_getter))
        == "未知指标 'first_kill_step'"
    )
    assert (
        _val_err(lambda: rows(pts, [MetricBinary("+", "first_kill_step", 1)], metric_value=_synth_getter))
        == "未知指标 'first_kill_step'"
    )
    edge = _multi_edge_points()
    assert (
        _val_err(lambda: rows(edge, [MetricBinary("+", "kills", 1)], metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: pareto(edge, [G, "kills"], metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None，无法比较"
    )
    assert (
        _val_err(lambda: score(edge, {G: 1.0, "kills": 1.0}, metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None，无法评分"
    )
    assert _val_err(lambda: pareto(pts, [G], maximize=["kills"], metric_value=_synth_getter)) == (
        "maximize 含有不在 metrics 中的指标: 'kills'"
    )

    # 5) 不改入参
    assert [p.name for p in pts] == ["a", "b", "c", "d", "e", "f"]


def test_sort_key_cse_on_walkthrough_d_lmkd():
    """走查 LA：走查 D（lmkd 2×2 4 点）—— WhatIfResult.rows / pareto / score / best 的节点列共用上下文，取值与旧口径一致。"""
    res = _walk_d_grid()
    assert len(res) == 4 and isinstance(res, WhatIfResult)
    assert res.values("kills") == [1, 0, 0, 0]
    p0, p1, p2, p3 = res.points
    G_SOME = MetricGroupAggregate("avg_by", SOME, "kills")
    # 组 SOME=40 → (1 + 0)/2 = 0.5；组 SOME=6 → 0.0，列 [0.5, 0.5, 0.0, 0.0]；G − kills = [−0.5, 0.5, 0.0, 0.0]
    D_SOME = MetricBinary("-", G_SOME, "kills")
    g_name = "avg_by(backpressure.some_threshold, kills)"
    d_name = "(avg_by(backpressure.some_threshold, kills) - kills)"

    # 1) rows：指标名列 + 两个共享聚合的节点列
    rr = res.rows(["kills", G_SOME, D_SOME])
    assert len(rr) == 4
    assert rr[0]["kills"] == 1 and rr[0][g_name] == 0.5 and rr[0][d_name] == -0.5
    assert rr[1]["kills"] == 0 and rr[1][g_name] == 0.5 and rr[1][d_name] == 0.5
    assert rr[2]["kills"] == 0 and rr[2][g_name] == 0.0 and rr[2][d_name] == 0.0
    assert rr[3]["kills"] == 0 and rr[3][g_name] == 0.0 and rr[3][d_name] == 0.0
    # 重复节点列 / 折叠等价节点同列同名同值
    rr_dup = res.rows([G_SOME, G_SOME, MetricGroupAggregate("avg_by", SOME, MetricBinary("*", "kills", 1))])
    assert [row[g_name] for row in rr_dup] == [0.5, 0.5, 0.0, 0.0]

    # 2) pareto：与 7.66 / 7.67 已知结果一致，重复节点列不改前沿
    assert _ids(res.pareto([G_SOME, "kills"])) == (id(p2),)
    assert _ids(res.pareto([G_SOME, G_SOME, "kills"])) == (id(p2),)
    assert _ids(res.pareto(["kills", G_SOME], maximize=["kills"])) == (id(p0), id(p2))

    # 3) score：单节点权重已知结果；双节点权重与按列手算参考值一致
    r = res.score({G_SOME: 1.0})
    assert _ids([p for p, _v in r]) == (id(p2), id(p3), id(p0), id(p1))
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 1.0, 1.0], 1e-6)
    r2 = res.score({G_SOME: 0.4, D_SOME: 0.6})
    expected = _ref_min_score([[0.5, 0.5, 0.0, 0.0], [-0.5, 0.5, 0.0, 0.0]], [0.4, 0.6])
    order = sorted(range(4), key=lambda i: (expected[i], i))
    assert _ids([p for p, _v in r2]) == tuple(id(res.points[i]) for i in order)
    assert _close_seq([v for _p, v in r2], [expected[i] for i in order], 1e-9)

    # 4) best 不变；原结果不被修改
    assert _ids([res.best(G_SOME)]) == (id(p2),)
    assert len(res) == 4
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))
    assert res.values("kills") == [1, 0, 0, 0]


def test_sort_key_cse_on_walkthrough_o_memcg():
    """走查 LB：走查 O（memcg 6 点 3×2）—— MemcgWhatIfResult.rows / pareto / score / best 的节点列共用上下文，取值与旧口径一致。"""
    o = _walk_o_grid()
    assert len(o) == 6 and isinstance(o, MemcgWhatIfResult)
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = o.points
    G_O = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    # 组 0 → 2 700.0；组 1 000 → (2 900 + 3 350)/2 = 3 125.0；组 1 600 → (2 900 + 3 200)/2 = 3 050.0
    # 列 [2 700, 2 700, 3 125, 3 125, 3 050, 3 050]；G − free = [0, 0, 225, −225, 150, −150]
    D_O = MetricBinary("-", G_O, "free_kb")
    g_name = "avg_by(group.bg.high_kb, free_kb)"
    d_name = "(avg_by(group.bg.high_kb, free_kb) - free_kb)"

    # 1) rows
    rr = o.rows(["free_kb", G_O, D_O])
    assert len(rr) == 6
    assert rr[0]["free_kb"] == 2_700 and rr[0][g_name] == 2_700.0 and rr[0][d_name] == 0.0
    assert rr[1]["free_kb"] == 2_700 and rr[1][g_name] == 2_700.0 and rr[1][d_name] == 0.0
    assert rr[2]["free_kb"] == 2_900 and rr[2][g_name] == 3_125.0 and rr[2][d_name] == 225.0
    assert rr[3]["free_kb"] == 3_350 and rr[3][g_name] == 3_125.0 and rr[3][d_name] == -225.0
    assert rr[4]["free_kb"] == 2_900 and rr[4][g_name] == 3_050.0 and rr[4][d_name] == 150.0
    assert rr[5]["free_kb"] == 3_200 and rr[5][g_name] == 3_050.0 and rr[5][d_name] == -150.0
    rr_dup = o.rows([G_O, MetricGroupAggregate("avg_by", BG_HIGH, MetricBinary("*", "free_kb", 1))])
    assert [row[g_name] for row in rr_dup] == [2_700.0, 2_700.0, 3_125.0, 3_125.0, 3_050.0, 3_050.0]

    # 2) pareto：与 7.66 已知结果一致，重复节点列不改前沿
    assert _ids(o.pareto([G_O, "free_kb"])) == (id(o0),)
    assert _ids(o.pareto([G_O, G_O, "free_kb"])) == (id(o0),)
    assert _ids(o.pareto([G_O, "free_kb"], maximize=[G_O])) == (id(o0), id(o2))
    assert _ids(o.pareto([G_O, "free_kb"], maximize=["free_kb"])) == (id(o0), id(o3), id(o5))

    # 3) score：已知单节点 / 混合指标名结果；双节点权重与按列手算参考值一致
    r = o.score({G_O: 1.0})
    assert _ids([p for p, _v in r]) == (id(o0), id(o1), id(o4), id(o5), id(o2), id(o3))
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 0.823529, 0.823529, 1.0, 1.0], 1e-6)
    rm = o.score({G_O: 1.0, "free_kb": 1.0})
    assert _ids([p for p, _v in rm]) == (id(o0), id(o1), id(o4), id(o2), id(o5), id(o3))
    assert _close_seq([v for _p, v in rm], [0.0, 0.0, 1.131222, 1.307692, 1.59276, 2.0], 1e-6)
    r2 = o.score({G_O: 0.25, D_O: 0.75})
    col_g = [2_700.0, 2_700.0, 3_125.0, 3_125.0, 3_050.0, 3_050.0]
    col_d = [0.0, 0.0, 225.0, -225.0, 150.0, -150.0]
    expected = _ref_min_score([col_g, col_d], [0.25, 0.75])
    order = sorted(range(6), key=lambda i: (expected[i], i))
    assert _ids([p for p, _v in r2]) == tuple(id(o.points[i]) for i in order)
    assert _close_seq([v for _p, v in r2], [expected[i] for i in order], 1e-9)

    # 4) best 不变；原结果不被修改
    assert _ids([o.best(G_O)]) == (id(o0),)
    assert len(o) == 6
    assert _ids(o.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
