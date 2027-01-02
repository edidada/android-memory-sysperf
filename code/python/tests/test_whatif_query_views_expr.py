"""查询展示侧六入口接纳排序键表达式（`values` / `rows` / `marginal` / `pivot` / `pivot3` / `pivot_n`；7.67；knowledge/04 第 4.52 节）。

7.66 报告 §6 遗留第 1 条前半的展示侧与第 3 条「`rows()` 不输出表达式列」在 7.67 补上：

- 纯层（`whatif_query`）：`values` 的 `metric`、`marginal` / `pivot` / `pivot3` / `pivot_n` 的 `metric`、`rows` 的 `metrics`
  每项除指标名字符串外还接受 7.65 的十类排序键表达式节点（可任意嵌套），六个函数各新增末尾可选参数 `axis_getter`
  （默认 `point_axis`）：
  - `values` / `rows` 走 `_normalize_rank_key` + `_metric_column` 取整列：折成指标名（`kills + 0`）走指标名口径返回**原始值**、
    折成数值常量（`kills - kills` → `0.0`）每点同值、其余节点经 `sort_key_values` 在整个 `points` 上求一条 `float` 列；
  - `marginal` / `pivot*` 先做轴校验，再在**整张 `points`** 上取节点列（聚合 / 分组节点基准是整个候选点集），逐点
    `numeric_metric(raw, label)` 后分桶 / 分格求均值（空桶 / 空格 0.0）；
  - `rows` 的 `metrics` 全为非节点时走旧行循环（逐点逐项 `metric_value(p, m)`，报错时机与文案逐字不变）；含至少一个节点时
    逐列取整列再拼行，表达式列名（字典键）是归一后的指标名（折成指标名时与指标名列同键同值）或 `describe_sort_key` 文本
    （`avg_by(g, kills)`、`(kills - avg_by(g, kills))`、`0.0`），同名后写覆盖先写；
- 三个 what-if 结果类（`lmkd_whatif.WhatIfResult` / `memcg_whatif.MemcgWhatIfResult` /
  `memcg_global_whatif.MemcgGlobalWhatIfResult`）的 `values / marginal / pivot / pivot3 / pivot_n / rows` 仅签名放宽为
  `Any` / `Sequence[Any]` + docstring，函数体零改动（`point_axis` 为默认 `axis_getter`）；
- 指标名字符串与非节点的非法值（`123` / `None` / 过滤器节点）逐字沿用旧口径（`未知指标 ...`、`指标 '...' 不是数值: ...`、
  轴校验顺序不变）。

走查 KN ~ KS（对应 knowledge/04 4.52.1）。
"""

from types import SimpleNamespace

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfResult, run_grid
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from sysperf.memcg_cost_benefit import run_memcg_cost_benefit_scan
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan
from sysperf.memcg_global_filter import (
    MetricAggregate,
    MetricBinary,
    MetricCall,
    MetricGroupAggregate,
    MetricNeg,
    describe_sort_key,
)
from sysperf.memcg_global_whatif import MemcgGlobalWhatIfResult, run_memcg_global_grid
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.whatif_query import (
    marginal,
    pivot,
    pivot3,
    pivot_n,
    rows,
    values,
)

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
LOW = "link.low_kb"


def _canon(name: str) -> str:
    return name


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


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


def _eq_map(actual, expected, tol: float = 1e-9) -> bool:
    """字典比较：键序列（含顺序）一致且逐键数值在容差内（用来钉住 pivot* 的展开顺序）。"""
    if list(actual.keys()) != list(expected.keys()):
        return False
    return all(_close(actual[k], expected[k], tol) for k in expected)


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


def _ci_groups():
    return [MemcgGroupConfig("app")]


def _ci_members():
    return [
        MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
        MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _ci_steps():
    return [
        (0, [MemcgCharge(103, anon_kb=200)]),
        (500, []),
        (1000, []),
    ]


def _ci_config():
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)


def _ci_link(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True):
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(
            min_adj=min_adj,
            kill_timeout_ms=kill_timeout_ms,
            kill_heaviest=kill_heaviest,
        ),
    )


def _cp_scan():
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _di_report():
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


def _cp_params(res):
    return [(p.params[MIN_ADJ], p.params[TIMEOUT]) for p in res.points]


# ---------------------------------------------------------------------------
# 合成点表与助手
# ---------------------------------------------------------------------------


def _nested_points():
    """合成 6 点表：g = X(a / b / e)、Y(c / d / f)；h = 1(a / c / e / f)、2(b / d)。

    kills [4, 8, 10, 9, 6, 3]、reclaimed [3, 2, 4, 1, 2, 5]。
    """
    rows = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 4, "reclaimed": 3}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8, "reclaimed": 2}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 10, "reclaimed": 4}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 9, "reclaimed": 1}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 6, "reclaimed": 2}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 3, "reclaimed": 5}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _multi_edge_points():
    """双轴报错点表：("A",1) kills [2,4]；("A",2) kills 全 None；("B",1) kills [7,None]。"""
    rows = [
        ("ok1", {"g": "A", "h": 1}, {"kills": 2, "nil": None, "flag": True, "text": "x"}),
        ("ok2", {"g": "A", "h": 1}, {"kills": 4, "nil": None, "flag": False, "text": "y"}),
        ("nil1", {"g": "A", "h": 2}, {"kills": None, "nil": None, "flag": False, "text": "y"}),
        ("nil2", {"g": "A", "h": 2}, {"kills": None, "nil": None, "flag": False, "text": "y"}),
        ("one1", {"g": "B", "h": 1}, {"kills": 7, "nil": None, "flag": False, "text": "y"}),
        ("one2", {"g": "B", "h": 1}, {"kills": None, "nil": None, "flag": False, "text": "y"}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _cube_points():
    """合成 8 点立方体：g = X / Y、h = 1 / 2、k = p / q，kills 按 product 顺序 1 ~ 8。"""
    out = []
    kills = 1
    for g in ("X", "Y"):
        for h in (1, 2):
            for k in ("p", "q"):
                out.append(
                    SimpleNamespace(
                        name=f"{g}-{h}-{k}",
                        params={"n": kills - 1, "g": g, "h": h, "k": k},
                        summary={"kills": kills},
                    )
                )
                kills += 1
    return out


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


# ---------------------------------------------------------------------------
# 7.67：查询展示侧六入口（values / rows / marginal / pivot / pivot3 / pivot_n）接纳排序键表达式
# ---------------------------------------------------------------------------


def test_query_views_pure_layer():
    """走查 KN：纯层 —— values / rows / marginal / pivot / pivot_n 接纳排序键表达式节点（分组均值 / 逐点差 / 折指标名 / 折常量 / 自定义 axis_getter / 报错 / 空集）。"""
    pts = _nested_points()
    a, b, c, d, e, f = pts
    assert len(pts) == 6
    av = {"g": ("X", "Y"), "h": (1, 2)}
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "kills")
    diff = MetricBinary("-", "kills", G)
    zero = MetricBinary("-", "kills", "kills")
    twice = MetricBinary("*", "kills", 2)
    folded_kills = MetricBinary("+", "kills", 0)

    # 1) values：裸指标名旧口径；分组均值；逐点差；折指标名（原始 int）；折常量；逐点算术；abs(-kills)
    assert values(pts, "kills", metric_value=_synth_getter) == [4, 8, 10, 9, 6, 3]
    assert _close_seq(
        values(pts, G, metric_value=_synth_getter),
        [6.0, 6.0, 22 / 3, 22 / 3, 6.0, 22 / 3],
    )
    assert _close_seq(
        values(pts, H, metric_value=_synth_getter),
        [5.75, 8.5, 5.75, 8.5, 5.75, 5.75],
    )
    assert _close_seq(
        values(pts, diff, metric_value=_synth_getter),
        [-2.0, 2.0, 8 / 3, 5 / 3, 0.0, -13 / 3],
    )
    assert _close_seq(
        values(pts, twice, metric_value=_synth_getter),
        [8.0, 16.0, 20.0, 18.0, 12.0, 6.0],
    )
    assert values(pts, folded_kills, metric_value=_synth_getter) == [4, 8, 10, 9, 6, 3]
    assert all(
        isinstance(v, int) for v in values(pts, folded_kills, metric_value=_synth_getter)
    )
    assert values(pts, zero, metric_value=_synth_getter) == [0.0] * 6
    assert values(
        pts, MetricCall("abs", MetricNeg("kills")), metric_value=_synth_getter
    ) == values(pts, "kills", metric_value=_synth_getter)
    # 空点集 / 非法值 / 表达式内报错
    assert values([], G, metric_value=_synth_getter) == []
    assert values([], "kills", metric_value=_synth_getter) == []
    assert values([], MetricBinary("+", "kills", 1), metric_value=_synth_getter) == []
    assert (
        _val_err(
            lambda: values([], MetricAggregate("avg", "kills"), metric_value=_synth_getter)
        )
        == "聚合函数 'avg' 的指标 'kills' 在候选点集里没有任何数值（共 0 个点）"
    )
    assert (
        _val_err(lambda: values(pts, "bogus", metric_value=_synth_getter))
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(lambda: values(pts, 123, metric_value=_synth_getter))
        == "未知指标 123"
    )
    assert (
        _val_err(lambda: values(pts, None, metric_value=_synth_getter))
        == "未知指标 None"
    )
    assert (
        _val_err(
            lambda: values(
                pts, MetricGroupAggregate("avg_by", "g", "bogus"), metric_value=_synth_getter
            )
        )
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: values(
                _multi_edge_points(),
                MetricBinary("+", "kills", 1),
                metric_value=_synth_getter,
            )
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    # 自定义 axis_getter：无 params 5 点表（g=X 组 16/3、g=Y 组 6.0）
    flat = _flat_axis_points()
    flat_g = MetricGroupAggregate("avg_by", "g", "kills")
    assert _close_seq(
        values(flat, flat_g, metric_value=_synth_getter, axis_getter=_synth_axis),
        [16 / 3, 16 / 3, 16 / 3, 6.0, 6.0],
    )
    assert (
        _val_err(lambda: values(flat, flat_g, metric_value=_synth_getter))
        == "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"
    )

    # 2) rows：旧路径（全指标名）逐行原值；含节点列后列名 = 指标名 / describe_sort_key 文本
    assert rows(pts, ["kills", "reclaimed"], metric_value=_synth_getter)[0] == {
        "n": 0,
        "g": "X",
        "h": 1,
        "kills": 4,
        "reclaimed": 3,
    }
    r = rows(pts, ["reclaimed", G], metric_value=_synth_getter)
    assert list(r[0].keys()) == ["n", "g", "h", "reclaimed", "avg_by(g, kills)"]
    assert r[0]["reclaimed"] == 3 and _close(r[0]["avg_by(g, kills)"], 6.0)
    assert r[2]["reclaimed"] == 4 and _close(r[2]["avg_by(g, kills)"], 22 / 3)
    assert _close(r[5]["avg_by(g, kills)"], 22 / 3)
    r = rows(pts, [diff], metric_value=_synth_getter)
    assert describe_sort_key(diff) == "(kills - avg_by(g, kills))"
    assert list(r[0].keys()) == ["n", "g", "h", "(kills - avg_by(g, kills))"]
    assert _close(r[2]["(kills - avg_by(g, kills))"], 8 / 3)
    assert _close(r[4]["(kills - avg_by(g, kills))"], 0.0)
    r = rows(pts, [zero], metric_value=_synth_getter)
    # 未归一的节点 describe 为 "(kills - kills)"；归一后折成 float 0.0，列名按常量文本 "0.0"
    assert describe_sort_key(zero) == "(kills - kills)"
    assert [row["0.0"] for row in r] == [0.0] * 6
    # 折指标名节点：列名与指标名列同键，值取原始值（int）
    r = rows(pts, [folded_kills], metric_value=_synth_getter)
    assert list(r[0].keys()) == ["n", "g", "h", "kills"]
    assert [row["kills"] for row in r] == [4, 8, 10, 9, 6, 3]
    assert rows(pts, ["kills", folded_kills], metric_value=_synth_getter) == rows(
        pts, [folded_kills, "kills"], metric_value=_synth_getter
    ) == rows(pts, ["kills"], metric_value=_synth_getter)
    # rows：含节点时的空点集 / 非法值 / 表达式与聚合报错 / 生成器入参
    assert rows([], [G], metric_value=_synth_getter) == []
    assert rows([], ["bogus"], metric_value=_synth_getter) == []
    assert (
        _val_err(lambda: rows(pts, [G, "bogus"], metric_value=_synth_getter))
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(lambda: rows(pts, [G, 123], metric_value=_synth_getter))
        == "未知指标 123"
    )
    assert (
        _val_err(
            lambda: rows(
                _multi_edge_points(), [MetricBinary("+", "kills", 1)], metric_value=_synth_getter
            )
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: rows([], [MetricAggregate("avg", "kills")], metric_value=_synth_getter)
        )
        == "聚合函数 'avg' 的指标 'kills' 在候选点集里没有任何数值（共 0 个点）"
    )
    assert rows(pts, (m for m in [zero]), metric_value=_synth_getter)[0]["0.0"] == 0.0

    # 3) marginal：主效应（分组均值 H 按 g / 按 h；twice 按 g；折常量；空桶 0.0；空点集 0.0）
    assert _eq_map(
        marginal(("g", "h"), av, pts, "g", G, canonicalize=_canon, metric_value=_synth_getter),
        {"X": 6.0, "Y": 22 / 3},
    )
    assert _eq_map(
        marginal(("g", "h"), av, pts, "g", H, canonicalize=_canon, metric_value=_synth_getter),
        {"X": 20 / 3, "Y": 20 / 3},
    )
    assert _eq_map(
        marginal(("g", "h"), av, pts, "h", H, canonicalize=_canon, metric_value=_synth_getter),
        {1: 5.75, 2: 8.5},
    )
    assert _eq_map(
        marginal(("g", "h"), av, pts, "g", twice, canonicalize=_canon, metric_value=_synth_getter),
        {"X": 12.0, "Y": 44 / 3},
    )
    assert _eq_map(
        marginal(("g", "h"), av, pts, "g", zero, canonicalize=_canon, metric_value=_synth_getter),
        {"X": 0.0, "Y": 0.0},
    )
    assert _eq_map(
        marginal(
            ("g", "h"), av, pts, "g", G, canonicalize=_canon, metric_value=_synth_getter
        ),
        marginal(
            ("g", "h"), av, pts, "g", "kills", canonicalize=_canon, metric_value=_synth_getter
        ),
    )
    assert _eq_map(
        marginal(
            ("g", "h"),
            {"g": ("X", "Y", "Z"), "h": (1, 2)},
            pts,
            "g",
            G,
            canonicalize=_canon,
            metric_value=_synth_getter,
        ),
        {"X": 6.0, "Y": 22 / 3, "Z": 0.0},
    )
    assert marginal(
        ("g", "h"),
        av,
        [],
        "g",
        MetricBinary("+", "kills", 1),
        canonicalize=_canon,
        metric_value=_synth_getter,
    ) == {"X": 0.0, "Y": 0.0}
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"), av, pts, "zz", G, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知轴 'zz'（本网格的轴: g, h）"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"), av, pts, "g", "bogus", canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"), av, pts, "g", 123, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知指标 123"
    )
    multi = _multi_edge_points()
    av_multi = {"g": ("A", "B"), "h": (1, 2)}
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                MetricBinary("+", "kills", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"), av_multi, multi, "g", "nil", canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "指标 'nil' 不是数值: None"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                MetricAggregate("avg", "nil"),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 6 个点）"
    )

    # 4) pivot：两轴交叉表（H 每格同组值；twice 每格均值；空单元格补 0.0；空点集全 0.0）
    assert _eq_map(
        pivot(
            ("g", "h"), av, pts, "g", "h", H, canonicalize=_canon, metric_value=_synth_getter
        ),
        {("X", 1): 5.75, ("X", 2): 8.5, ("Y", 1): 5.75, ("Y", 2): 8.5},
    )
    assert _eq_map(
        pivot(
            ("g", "h"), av, pts, "g", "h", twice, canonicalize=_canon, metric_value=_synth_getter
        ),
        {("X", 1): 10.0, ("X", 2): 16.0, ("Y", 1): 13.0, ("Y", 2): 18.0},
    )
    assert _eq_map(
        pivot(
            ("g", "h"),
            {"g": ("X", "Y"), "h": (1, 2, 3)},
            pts,
            "g",
            "h",
            G,
            canonicalize=_canon,
            metric_value=_synth_getter,
        ),
        {
            ("X", 1): 6.0,
            ("X", 2): 6.0,
            ("X", 3): 0.0,
            ("Y", 1): 22 / 3,
            ("Y", 2): 22 / 3,
            ("Y", 3): 0.0,
        },
    )
    assert pivot(
        ("g", "h"), av, [], "g", "h", twice, canonicalize=_canon, metric_value=_synth_getter
    ) == {("X", 1): 0.0, ("X", 2): 0.0, ("Y", 1): 0.0, ("Y", 2): 0.0}
    assert (
        _val_err(
            lambda: pivot(
                ("g", "h"), av, pts, "g", "g", G, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "pivot 需要两个不同的轴"
    )
    assert (
        _val_err(
            lambda: pivot(
                ("g", "h"), av, pts, "zz", "h", G, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知轴 'zz'（本网格的轴: g, h）"
    )
    assert (
        _val_err(
            lambda: pivot(
                ("g", "h"), av, pts, "g", "h", "bogus", canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知指标 'bogus'"
    )

    # 5) pivot_n：1 轴与 marginal 同值、2 轴与 pivot 同值、键序按 axes 给定顺序（转置）
    pn_g = pivot_n(
        ("g", "h"), av, pts, ["g"], G, canonicalize=_canon, metric_value=_synth_getter
    )
    assert list(pn_g.keys()) == [("X",), ("Y",)]
    assert _eq_map(pn_g, {("X",): 6.0, ("Y",): 22 / 3})
    assert pivot_n(
        ("g", "h"), av, pts, ["g", "h"], twice, canonicalize=_canon, metric_value=_synth_getter
    ) == pivot(
        ("g", "h"), av, pts, "g", "h", twice, canonicalize=_canon, metric_value=_synth_getter
    )
    pn_hg = pivot_n(
        ("g", "h"), av, pts, ["h", "g"], diff, canonicalize=_canon, metric_value=_synth_getter
    )
    assert list(pn_hg.keys()) == [(1, "X"), (1, "Y"), (2, "X"), (2, "Y")]
    assert _eq_map(pn_hg, {(1, "X"): -1.0, (1, "Y"): -5 / 6, (2, "X"): 2.0, (2, "Y"): 5 / 3})
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"), av, pts, "g", G, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "axes 必须是轴名序列（如 ['g']），不能只传一个字符串 'g'"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"), av, pts, [], G, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "pivot_n 至少需要一个轴"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"), av, pts, ["g", "g"], G, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "pivot_n 需要 2 个不同的轴（'g' 重复）"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"), av, pts, ["g", "zz"], G, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知轴 'zz'（本网格的轴: g, h）"
    )
    # 纯层入口不改入参
    assert len(pts) == 6
    assert [p.summary["kills"] for p in pts] == [4, 8, 10, 9, 6, 3]
    assert (a, b, c, d, e, f) == tuple(pts)


def test_query_views_pivot3_on_cube():
    """走查 KO：纯层三轴 —— 8 点立方体上 pivot3 / pivot_n 接纳逐点表达式、分组聚合、多轴分组聚合（含 rows 列名 avg_by((g, h), kills)）。"""
    cube = _cube_points()
    assert len(cube) == 8
    av = {"g": ("X", "Y"), "h": (1, 2), "k": ("p", "q")}
    twice = MetricBinary("*", "kills", 2)
    g_avg = MetricGroupAggregate("avg_by", "g", "kills")
    gh_avg = MetricGroupAggregate("avg_by", ("g", "h"), "kills")
    keys = [
        ("X", 1, "p"),
        ("X", 1, "q"),
        ("X", 2, "p"),
        ("X", 2, "q"),
        ("Y", 1, "p"),
        ("Y", 1, "q"),
        ("Y", 2, "p"),
        ("Y", 2, "q"),
    ]
    # 多轴分组节点 (g, h)：组均值 [1.5, 1.5, 3.5, 3.5, 5.5, 5.5, 7.5, 7.5]
    assert values(cube, gh_avg, metric_value=_synth_getter) == [
        1.5,
        1.5,
        3.5,
        3.5,
        5.5,
        5.5,
        7.5,
        7.5,
    ]

    # 1) pivot3：逐点表达式（每格一个点，键按 g → h → k product 展开）
    p3 = pivot3(
        ("g", "h", "k"),
        av,
        cube,
        "g",
        "h",
        "k",
        twice,
        canonicalize=_canon,
        metric_value=_synth_getter,
    )
    assert list(p3.keys()) == keys
    assert _eq_map(p3, dict(zip(keys, [2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0, 16.0])))

    # 2) pivot3：分组聚合（g=X 四个格都 2.5、g=Y 四个格都 6.5）
    p3g = pivot3(
        ("g", "h", "k"),
        av,
        cube,
        "g",
        "h",
        "k",
        g_avg,
        canonicalize=_canon,
        metric_value=_synth_getter,
    )
    assert _eq_map(p3g, {k: (2.5 if k[0] == "X" else 6.5) for k in keys})

    # 3) pivot3：多轴分组 (g, h) —— 每格 = 所属 (g, h) 组均值
    p3gh = pivot3(
        ("g", "h", "k"),
        av,
        cube,
        "g",
        "h",
        "k",
        gh_avg,
        canonicalize=_canon,
        metric_value=_synth_getter,
    )
    assert _eq_map(
        p3gh,
        {
            ("X", 1, "p"): 1.5,
            ("X", 1, "q"): 1.5,
            ("X", 2, "p"): 3.5,
            ("X", 2, "q"): 3.5,
            ("Y", 1, "p"): 5.5,
            ("Y", 1, "q"): 5.5,
            ("Y", 2, "p"): 7.5,
            ("Y", 2, "q"): 7.5,
        },
    )

    # 4) pivot 两轴在立方体上对未选中的 k 取均值；pivot_n([g, h]) 与 pivot 等价
    p2 = pivot(
        ("g", "h", "k"), av, cube, "g", "h", twice, canonicalize=_canon, metric_value=_synth_getter
    )
    assert _eq_map(p2, {("X", 1): 3.0, ("X", 2): 7.0, ("Y", 1): 11.0, ("Y", 2): 15.0})
    assert p2 == pivot_n(
        ("g", "h", "k"),
        av,
        cube,
        ["g", "h"],
        twice,
        canonicalize=_canon,
        metric_value=_synth_getter,
    )
    # pivot_n([h, k], avg_by((g, h), kills))：(1,p)/(1,q) 3.5、(2,p)/(2,q) 5.5
    assert _eq_map(
        pivot_n(
            ("g", "h", "k"),
            av,
            cube,
            ["h", "k"],
            gh_avg,
            canonicalize=_canon,
            metric_value=_synth_getter,
        ),
        {(1, "p"): 3.5, (1, "q"): 3.5, (2, "p"): 5.5, (2, "q"): 5.5},
    )
    assert _eq_map(
        pivot_n(
            ("g", "h", "k"),
            av,
            cube,
            ["g", "h", "k"],
            g_avg,
            canonicalize=_canon,
            metric_value=_synth_getter,
        ),
        dict(zip(keys, [2.5] * 4 + [6.5] * 4)),
    )
    # rows：多轴分组列名 avg_by((g, h), kills)
    rr = rows(cube, [gh_avg], metric_value=_synth_getter)
    assert list(rr[0].keys()) == ["n", "g", "h", "k", "avg_by((g, h), kills)"]
    assert [row["avg_by((g, h), kills)"] for row in rr] == [
        1.5,
        1.5,
        3.5,
        3.5,
        5.5,
        5.5,
        7.5,
        7.5,
    ]
    # 错误：三轴重复 / 未知轴（按 a → b → c 顺序校验）/ 表达式内未知指标
    assert (
        _val_err(
            lambda: pivot3(
                ("g", "h", "k"), av, cube, "g", "h", "g", twice, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "pivot3 需要三个不同的轴"
    )
    assert (
        _val_err(
            lambda: pivot3(
                ("g", "h"),
                {"g": ("X", "Y"), "h": (1, 2)},
                _nested_points(),
                "g",
                "h",
                "k",
                twice,
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "未知轴 'k'（本网格的轴: g, h）"
    )
    assert (
        _val_err(
            lambda: pivot3(
                ("g", "h", "k"),
                av,
                cube,
                "g",
                "h",
                "k",
                MetricGroupAggregate("avg_by", "g", "bogus"),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "未知指标 'bogus'"
    )


def test_query_views_on_walkthrough_d_lmkd():
    """走查 KP：走查 D（lmkd 2×2 4 点）—— WhatIfResult 的 values / rows / marginal / pivot / pivot_n 接纳表达式键。"""
    res = _walk_d_grid()
    assert len(res) == 4 and isinstance(res, WhatIfResult)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points
    G_SOME = MetricGroupAggregate("avg_by", SOME, "kills")
    zero = MetricBinary("-", "kills", "kills")
    twice = MetricBinary("*", "kills", 2)
    folded_kills = MetricBinary("+", "kills", 0)
    folded_first_kill = MetricBinary("+", "first_kill_step", 0)

    # 1) values：分组均值列 [0.5, 0.5, 0.0, 0.0]、折指标名（原始 int）、折常量、逐点算术
    assert res.values(G_SOME) == [0.5, 0.5, 0.0, 0.0]
    assert res.values(folded_kills) == [1, 0, 0, 0]
    assert all(isinstance(v, int) for v in res.values(folded_kills))
    assert res.values(zero) == [0.0, 0.0, 0.0, 0.0]
    assert res.values(twice) == [2.0, 0.0, 0.0, 0.0]
    assert (
        _val_err(lambda: res.values(MetricBinary("+", "first_kill_step", 1)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.values("bogus"))
        == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert (
        _val_err(lambda: res.values(123))
        == "未知指标 123（可用 summary 字段、first_kill_step、kill_steps）"
    )

    # 2) marginal：分组均值键按 SOME 平均 = kills 按 SOME 平均（每组等权）；按 THRASH 平均；折常量；折指标名
    assert _eq_map(res.marginal(SOME, G_SOME), {40.0: 0.5, 6.0: 0.0})
    assert _eq_map(res.marginal(SOME, G_SOME), res.marginal(SOME, "kills"))
    assert _eq_map(res.marginal(THRASH, G_SOME), {50.0: 0.25, 300.0: 0.25})
    assert _eq_map(res.marginal(SOME, twice), {40.0: 1.0, 6.0: 0.0})
    assert _eq_map(res.marginal(SOME, zero), {40.0: 0.0, 6.0: 0.0})
    assert _eq_map(res.marginal(SOME, folded_kills), {40.0: 0.5, 6.0: 0.0})
    assert (
        _val_err(lambda: res.marginal(SOME, "first_kill_step"))
        == "指标 'first_kill_step' 不是数值: None"
    )
    assert (
        _val_err(lambda: res.marginal(SOME, folded_first_kill))
        == "指标 'first_kill_step' 不是数值: None"
    )
    assert (
        _val_err(lambda: res.marginal(SOME, MetricBinary("+", "first_kill_step", 1)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.marginal(SOME, "bogus"))
        == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    axis_msg = _val_err(lambda: res.marginal("zz", G_SOME))
    assert axis_msg.startswith("无法识别的轴名 'zz'") and "lmkd.<LmkdConfig 字段>" in axis_msg

    # 3) pivot / pivot_n：分组均值键与指标名同表；twice / zero；键序按轴顺序
    assert _eq_map(
        res.pivot(SOME, THRASH, G_SOME),
        {(40.0, 50.0): 0.5, (40.0, 300.0): 0.5, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0},
    )
    assert _eq_map(res.pivot(SOME, THRASH, folded_kills), res.pivot(SOME, THRASH, "kills"))
    assert _eq_map(
        res.pivot(SOME, THRASH, twice),
        {(40.0, 50.0): 2.0, (40.0, 300.0): 0.0, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0},
    )
    assert _eq_map(
        res.pivot(SOME, THRASH, zero),
        {(40.0, 50.0): 0.0, (40.0, 300.0): 0.0, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0},
    )
    assert res.pivot(SOME, THRASH, G_SOME) == res.pivot_n([SOME, THRASH], G_SOME)
    assert _eq_map(res.pivot_n([SOME], G_SOME), {(40.0,): 0.5, (6.0,): 0.0})
    assert _eq_map(
        res.pivot_n([THRASH, SOME], G_SOME),
        {(50.0, 40.0): 0.5, (50.0, 6.0): 0.0, (300.0, 40.0): 0.5, (300.0, 6.0): 0.0},
    )
    assert _val_err(lambda: res.pivot3(SOME, THRASH, SOME, G_SOME)) == "pivot3 需要三个不同的轴"
    p3_msg = _val_err(lambda: res.pivot3(SOME, THRASH, "zz", G_SOME))
    assert p3_msg.startswith("无法识别的轴名 'zz'") and "lmkd.<LmkdConfig 字段>" in p3_msg
    assert (
        _val_err(lambda: res.pivot(SOME, THRASH, "bogus"))
        == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert (
        _val_err(lambda: res.pivot(SOME, THRASH, MetricBinary("+", "first_kill_step", 1)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )

    # 4) rows：含节点时列名 = 指标名 / describe_sort_key 文本；全指标名旧口径；折指标名列名同指标名
    rr = res.rows(["kills", G_SOME])
    assert len(rr) == 4
    g_name = "avg_by(backpressure.some_threshold, kills)"
    assert describe_sort_key(G_SOME) == g_name
    assert list(rr[0].keys()) == list(p0.params.keys()) + ["kills", g_name]
    assert set(p0.params) == set(res.axis_names)
    assert rr[0]["kills"] == 1 and _close(rr[0][g_name], 0.5)
    assert rr[2]["kills"] == 0 and _close(rr[2][g_name], 0.0)
    assert list(res.rows([zero])[0].keys())[-1] == "0.0"
    assert [row["0.0"] for row in res.rows([zero])] == [0.0] * 4
    assert res.rows([folded_kills]) == res.rows(["kills"])
    assert [row["kills"] for row in res.rows(["kills"])] == [1, 0, 0, 0]
    assert [row["first_kill_step"] for row in res.rows(["first_kill_step"])] == [2, None, None, None]
    assert res.rows([G_SOME, folded_kills])[0]["kills"] == 1
    assert res.rows([G_SOME, twice])[0]["(kills * 2)"] == 2.0
    assert (
        _val_err(lambda: res.rows([G_SOME, "bogus"]))
        == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert (
        _val_err(lambda: res.rows([MetricBinary("+", "first_kill_step", 1)]))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )

    # 5) 原结果不被修改
    assert len(res) == 4
    assert [id(p) for p in res.points] == [id(p0), id(p1), id(p2), id(p3)]
    assert res.values("kills") == [1, 0, 0, 0]


def test_query_views_on_walkthrough_o_memcg():
    """走查 KQ：走查 O（memcg 6 点 3×2）—— MemcgWhatIfResult 的 values / rows / marginal / pivot / pivot_n 接纳表达式键。"""
    o = _walk_o_grid()
    assert len(o) == 6 and isinstance(o, MemcgWhatIfResult)
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    fks = o.values("first_oom_kill_step")
    assert len(fks) == 6 and fks[0] is None
    o0, o1, o2, o3, o4, o5 = o.points
    G_O = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    diff = MetricBinary("-", "free_kb", G_O)
    zero = MetricBinary("-", "free_kb", "free_kb")

    # 1) values：分组均值列 [2700, 2700, 3125, 3125, 3050, 3050]；逐点差；折常量；折指标名（原始 int）
    assert o.values(G_O) == [2_700.0, 2_700.0, 3_125.0, 3_125.0, 3_050.0, 3_050.0]
    assert o.values(diff) == [0.0, 0.0, -225.0, 225.0, -150.0, 150.0]
    assert o.values(zero) == [0.0] * 6
    assert o.values(MetricBinary("+", "free_kb", 0)) == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # 2) marginal：按 BG_HIGH = free_kb 按 BG_HIGH；按 ZRAM 的逐点差主效应 {0: -125, 1000: 125}
    assert _eq_map(o.marginal(BG_HIGH, G_O), {0: 2_700.0, 1_000: 3_125.0, 1_600: 3_050.0})
    assert o.marginal(BG_HIGH, G_O) == o.marginal(BG_HIGH, "free_kb")
    assert _eq_map(o.marginal(ZRAM, diff), {0: -125.0, 1_000: 125.0})
    assert _eq_map(o.marginal(ZRAM, "free_kb"), {0: 8_500 / 3, 1_000: 9_250 / 3})
    assert _eq_map(o.marginal(ZRAM, MetricBinary("+", "free_kb", 0)), {0: 8_500 / 3, 1_000: 9_250 / 3})
    assert (
        _val_err(lambda: o.marginal(ZRAM, "first_oom_kill_step"))
        == "指标 'first_oom_kill_step' 不是数值: None"
    )
    assert (
        _val_err(lambda: o.marginal(ZRAM, MetricBinary("+", "first_oom_kill_step", 1)))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: o.marginal(ZRAM, "bogus"))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )

    # 3) pivot / pivot_n：逐点差交叉表与主效应一致；分组均值键与指标名同表
    assert _eq_map(
        o.pivot(BG_HIGH, ZRAM, diff),
        {
            (0, 0): 0.0,
            (0, 1_000): 0.0,
            (1_000, 0): -225.0,
            (1_000, 1_000): 225.0,
            (1_600, 0): -150.0,
            (1_600, 1_000): 150.0,
        },
    )
    assert o.pivot(BG_HIGH, ZRAM, G_O) == o.pivot_n([BG_HIGH, ZRAM], G_O)
    assert _eq_map(o.pivot_n([ZRAM], diff), {(0,): -125.0, (1_000,): 125.0})
    assert _eq_map(
        o.pivot(BG_HIGH, ZRAM, MetricBinary("+", "free_kb", 0)),
        o.pivot(BG_HIGH, ZRAM, "free_kb"),
    )
    assert (
        _val_err(lambda: o.pivot(BG_HIGH, ZRAM, "bogus"))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )

    # 4) rows：列名 avg_by(group.bg.high_kb, free_kb) / (free_kb - avg_by(...))
    rr = o.rows(["free_kb", G_O])
    g_name = "avg_by(group.bg.high_kb, free_kb)"
    assert len(rr) == 6
    assert describe_sort_key(G_O) == g_name
    assert list(rr[0].keys()) == list(o0.params.keys()) + ["free_kb", g_name]
    assert set(o0.params) == set(o.axis_names)
    assert rr[0][BG_HIGH] == 0 and rr[0][ZRAM] == 0
    assert rr[0]["free_kb"] == 2_700 and rr[0][g_name] == 2_700.0
    assert rr[3][BG_HIGH] == 1_000 and rr[3][ZRAM] == 1_000
    assert rr[3]["free_kb"] == 3_350 and rr[3][g_name] == 3_125.0
    d_name = describe_sort_key(diff)
    assert d_name == "(free_kb - avg_by(group.bg.high_kb, free_kb))"
    rr_d = o.rows([diff])
    assert list(rr_d[0].keys()) == list(o0.params.keys()) + [d_name]
    assert [row[d_name] for row in rr_d] == [0.0, 0.0, -225.0, 225.0, -150.0, 150.0]
    assert (
        _val_err(lambda: o.rows([G_O, "bogus"]))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert (
        _val_err(lambda: o.rows([MetricBinary("+", "first_oom_kill_step", 1)]))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )

    # 5) 原结果不被修改
    assert len(o) == 6
    assert [id(p) for p in o.points] == [id(o0), id(o1), id(o2), id(o3), id(o4), id(o5)]
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]


def test_query_views_on_global_walkthrough_cp_and_di():
    """走查 KR：整机联动 —— CP 2×2 网格与 DI 3 行报告的 grid 上，values / rows / marginal / pivot / pivot_n 接纳表达式键。"""
    # ---- CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4 and isinstance(res, MemcgGlobalWhatIfResult)
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    p0, p1, p2, p3 = res.points
    G_CP = MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_blocked_steps")
    G_KILLS = MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_kills")
    zero = MetricBinary("-", "lmkd_kills", "lmkd_kills")

    assert res.values(G_CP) == [1.0, 1.0, 3.0, 3.0]
    assert res.values(G_KILLS) == [2.0, 2.0, 1.0, 1.0]
    assert res.values(zero) == [0.0] * 4

    assert _eq_map(res.marginal(MIN_ADJ, G_CP), {800: 1.0, 850: 3.0})
    assert res.marginal(MIN_ADJ, G_CP) == res.marginal(MIN_ADJ, "lmkd_blocked_steps")
    assert _eq_map(res.marginal(MIN_ADJ, MetricBinary("+", "lmkd_kills", 0)), {800: 2.0, 850: 1.0})
    assert res.marginal(MIN_ADJ, MetricBinary("+", "lmkd_kills", 0)) == res.marginal(
        MIN_ADJ, "lmkd_kills"
    )
    assert _eq_map(res.marginal(TIMEOUT, G_CP), {0: 2.0, 1_000: 2.0})

    assert _eq_map(
        res.pivot(MIN_ADJ, TIMEOUT, "lmkd_blocked_steps"),
        {(800, 0): 0.0, (800, 1_000): 2.0, (850, 0): 3.0, (850, 1_000): 3.0},
    )
    assert _eq_map(
        res.pivot(MIN_ADJ, TIMEOUT, G_CP),
        {(800, 0): 1.0, (800, 1_000): 1.0, (850, 0): 3.0, (850, 1_000): 3.0},
    )
    assert _eq_map(
        res.pivot(MIN_ADJ, TIMEOUT, "lmkd_kills"),
        {(800, 0): 2.0, (800, 1_000): 2.0, (850, 0): 1.0, (850, 1_000): 1.0},
    )
    assert res.pivot(MIN_ADJ, TIMEOUT, G_CP) == res.pivot_n([MIN_ADJ, TIMEOUT], G_CP)
    assert _eq_map(
        res.pivot_n([TIMEOUT, MIN_ADJ], G_CP),
        {(0, 800): 1.0, (0, 850): 3.0, (1_000, 800): 1.0, (1_000, 850): 3.0},
    )
    assert (
        _val_err(lambda: res.pivot3(MIN_ADJ, TIMEOUT, LOW, G_CP))
        == f"未知轴 {LOW!r}（本网格的轴: {', '.join(res.axis_names)}）"
    )
    assert (
        _val_err(lambda: res.pivot(MIN_ADJ, TIMEOUT, "bogus"))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_under_min_step）"
    )

    rr = res.rows(["lmkd_blocked_steps", G_CP])
    g_name = "avg_by(link.lmkd.min_adj, lmkd_blocked_steps)"
    assert len(rr) == 4
    assert describe_sort_key(G_CP) == g_name
    assert list(rr[0].keys()) == list(p0.params.keys()) + ["lmkd_blocked_steps", g_name]
    assert rr[0][MIN_ADJ] == 800 and rr[0][TIMEOUT] == 0
    assert rr[0]["lmkd_blocked_steps"] == 0 and rr[0][g_name] == 1.0
    assert rr[2][MIN_ADJ] == 850 and rr[2][TIMEOUT] == 0
    assert rr[2]["lmkd_blocked_steps"] == 3 and rr[2][g_name] == 3.0
    k_name = "(lmkd_kills + 1)"
    assert describe_sort_key(MetricBinary("+", "lmkd_kills", 1)) == k_name
    assert [row[k_name] for row in res.rows([MetricBinary("+", "lmkd_kills", 1)])] == [
        3.0,
        3.0,
        2.0,
        2.0,
    ]
    assert (
        _val_err(lambda: res.rows([G_CP, "bogus"]))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert len(res) == 4
    assert [id(p) for p in res.points] == [id(p0), id(p1), id(p2), id(p3)]

    # ---- DI 3 行报告的 grid ----
    rep = _di_report()
    grid = rep.grid
    assert len(grid) == 3
    assert grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert grid.values("lmkd_kills") == [2, 2, 1]
    G_DI = MetricGroupAggregate("avg_by", TIMEOUT, "lmkd_blocked_steps")
    assert grid.values(G_DI) == [0.0, 2.0, 3.0]
    assert _eq_map(grid.marginal(TIMEOUT, G_DI), {0: 0.0, 1_000: 2.0, 2_000: 3.0})
    assert grid.marginal(TIMEOUT, G_DI) == grid.marginal(TIMEOUT, "lmkd_blocked_steps")
    assert _eq_map(
        grid.pivot_n([TIMEOUT], G_DI), {(0,): 0.0, (1_000,): 2.0, (2_000,): 3.0}
    )
    assert _eq_map(
        grid.pivot_n([TIMEOUT], MetricBinary("*", "lmkd_kills", 2)),
        {(0,): 4.0, (1_000,): 4.0, (2_000,): 2.0},
    )
    g_rows = grid.rows(["lmkd_kills", G_DI])
    d_name = "avg_by(link.lmkd.kill_timeout_ms, lmkd_blocked_steps)"
    assert describe_sort_key(G_DI) == d_name
    assert [r["lmkd_kills"] for r in g_rows] == [2, 2, 1]
    assert _close_seq([r[d_name] for r in g_rows], [0.0, 2.0, 3.0])
    assert len(rep) == 3


def test_query_views_legacy_contracts_and_errors():
    """走查 KS：旧口径回归 —— 全指标名路径、空点集、轴校验顺序与报错文案逐字不变。"""
    pts = _nested_points()
    av = {"g": ("X", "Y"), "h": (1, 2)}
    multi = _multi_edge_points()
    av_multi = {"g": ("A", "B"), "h": (1, 2)}

    # 1) 旧路径：指标名 / 空点集 / 逐行读值（None 原样保留，不校验）
    assert values(multi, "kills", metric_value=_synth_getter) == [2, 4, None, None, 7, None]
    assert rows(multi, ["kills"], metric_value=_synth_getter)[2] == {
        "g": "A",
        "h": 2,
        "kills": None,
    }
    assert rows(pts, ["kills"], metric_value=_synth_getter) == [
        {"n": 0, "g": "X", "h": 1, "kills": 4},
        {"n": 1, "g": "X", "h": 2, "kills": 8},
        {"n": 2, "g": "Y", "h": 1, "kills": 10},
        {"n": 3, "g": "Y", "h": 2, "kills": 9},
        {"n": 4, "g": "X", "h": 1, "kills": 6},
        {"n": 5, "g": "Y", "h": 1, "kills": 3},
    ]
    assert rows(pts, [], metric_value=_synth_getter)[0] == {"n": 0, "g": "X", "h": 1}
    assert rows([], ["bogus"], metric_value=_synth_getter) == []
    assert values([], "bogus", metric_value=_synth_getter) == []
    assert marginal(
        ("g", "h"), av, [], "g", "kills", canonicalize=_canon, metric_value=_synth_getter
    ) == {"X": 0.0, "Y": 0.0}
    assert marginal(
        ("g", "h"),
        av,
        [],
        "g",
        MetricBinary("+", "kills", 1),
        canonicalize=_canon,
        metric_value=_synth_getter,
    ) == {"X": 0.0, "Y": 0.0}
    assert pivot(
        ("g", "h"), av, [], "g", "h", "kills", canonicalize=_canon, metric_value=_synth_getter
    ) == {("X", 1): 0.0, ("X", 2): 0.0, ("Y", 1): 0.0, ("Y", 2): 0.0}
    assert pivot_n(
        ("g", "h"),
        av,
        [],
        ["g", "h"],
        MetricBinary("+", "kills", 1),
        canonicalize=_canon,
        metric_value=_synth_getter,
    ) == {("X", 1): 0.0, ("X", 2): 0.0, ("Y", 1): 0.0, ("Y", 2): 0.0}

    # 2) 旧文案逐字：未知指标 / 非数值 / 未知轴 / 轴校验顺序
    assert (
        _val_err(lambda: values(pts, "bogus", metric_value=_synth_getter))
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(lambda: values(pts, 123, metric_value=_synth_getter))
        == "未知指标 123"
    )
    assert (
        _val_err(lambda: rows(pts, ["bogus"], metric_value=_synth_getter))
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(lambda: rows(pts, "kills", metric_value=_synth_getter))
        == "未知指标 'k'"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"), av, pts, "g", "bogus", canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"), av, pts, "g", 123, canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知指标 123"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                "text",
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "指标 'text' 不是数值: 'x'"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                "nil",
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "指标 'nil' 不是数值: None"
    )
    assert (
        _val_err(
            lambda: pivot(
                ("g", "h"), av, pts, "g", "g", "kills", canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "pivot 需要两个不同的轴"
    )
    assert (
        _val_err(
            lambda: pivot(
                ("g", "h"), av, pts, "zz", "h", "kills", canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "未知轴 'zz'（本网格的轴: g, h）"
    )
    assert (
        _val_err(
            lambda: pivot(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                "h",
                "bogus",
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: pivot3(
                ("g", "h"),
                av,
                pts,
                "g",
                "h",
                "g",
                "kills",
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "pivot3 需要三个不同的轴"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"), av, pts, "g", "kills", canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "axes 必须是轴名序列（如 ['g']），不能只传一个字符串 'g'"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"), av, pts, [], "kills", canonicalize=_canon, metric_value=_synth_getter
            )
        )
        == "pivot_n 至少需要一个轴"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"),
                av,
                pts,
                ["g", "g"],
                "kills",
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "pivot_n 需要 2 个不同的轴（'g' 重复）"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"),
                av,
                pts,
                ["g", "zz"],
                "kills",
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "未知轴 'zz'（本网格的轴: g, h）"
    )
    # 轴校验先于节点求值：未知轴 / 轴重复 / axes 形态不对先报，再求表达式
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"),
                av,
                pts,
                "zz",
                MetricBinary("+", "kills", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "未知轴 'zz'（本网格的轴: g, h）"
    )
    assert (
        _val_err(
            lambda: pivot(
                ("g", "h"),
                av,
                pts,
                "g",
                "g",
                MetricBinary("+", "kills", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "pivot 需要两个不同的轴"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"),
                av,
                pts,
                ["g", "g"],
                MetricBinary("+", "kills", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "pivot_n 需要 2 个不同的轴（'g' 重复）"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"),
                av,
                pts,
                "g",
                MetricBinary("+", "kills", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "axes 必须是轴名序列（如 ['g']），不能只传一个字符串 'g'"
    )

    # 3) 节点路径的算术报错文案（None / bool / 非数值）与聚合空数值集
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                MetricBinary("+", "kills", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                MetricBinary("+", "flag", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert (
        _val_err(
            lambda: marginal(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                MetricBinary("+", "text", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(
            lambda: pivot(
                ("g", "h"),
                av_multi,
                multi,
                "g",
                "h",
                MetricBinary("+", "kills", 1),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: pivot_n(
                ("g", "h"),
                av_multi,
                multi,
                ["g"],
                MetricAggregate("avg", "nil"),
                canonicalize=_canon,
                metric_value=_synth_getter,
            )
        )
        == "聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 6 个点）"
    )
    assert (
        _val_err(
            lambda: rows(
                multi, [MetricBinary("+", "kills", 1)], metric_value=_synth_getter
            )
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: values(
                multi, MetricBinary("+", "text", 1), metric_value=_synth_getter
            )
        )
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(
            lambda: values(
                multi, MetricBinary("+", "flag", 1), metric_value=_synth_getter
            )
        )
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
