"""字符串语法糖节点指标位接纳表达式节点自测（7.70；knowledge/04 第 4.55 节）。

7.68 把叶子谓词 `MetricWhere` / `MetricBetween` 的指标位放宽为「非空 `str` 或十类排序键表达式节点」，但四个字符串
语法糖 `MetricContains` / `MetricStartswith` / `MetricEndswith` / `MetricRegex` 的指标位仍只收非空 `str`（7.69 报告 §6
遗留第 3 条）。7.70 把 `_check_sugar_metric` 改为「非空 `str` 或 `_is_metric_expr`」，`_check_between_metric` 直接委托它
（五个语法糖指标位同一口径）；四个类字段 `metric: str` → `Any`；`_fold_constants_expr` 四个语法糖分支各走
`_fold_metric_slot` 自动折叠（`(MetricBinary("+", "name", 0), "contains", "com")` → `MetricContains("name", "com")`）；
`_collect_aggregates` 分支改为 `isinstance(node, MetricWhere) or _is_sugar_node(node)`；`_describe_node` 改走 `_describe_arith`；
求值 `_predicate_actual` → `_arith_value` → `sugar_matches` 一行不改：表达式指标位求成 `float` 后报「不是字符串」文案。

走查 LC ~ LG（对应 knowledge/04 4.55.1）。
"""
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfResult, run_grid
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from sysperf.memcg_global_filter import (
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBetween,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricContains,
    MetricEndswith,
    MetricGroupAggregate,
    MetricGroupQuantile,
    MetricGroupWeighted,
    MetricGroupWeightedQuantile,
    MetricNeg,
    MetricNot,
    MetricQuantile,
    MetricRegex,
    MetricStartswith,
    MetricWeighted,
    MetricWhere,
    check_filter_expr,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
    fold_constants,
    normalize_filter,
    normalize_where,
)
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess

SUGAR_CLASSES = (MetricContains, MetricStartswith, MetricEndswith, MetricRegex)
SUGAR_OPS = ("contains", "startswith", "endswith", "regex")
SOME = "backpressure.some_threshold"
BG_HIGH = "group.bg.high_kb"


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(items) -> tuple:
    return tuple(id(p) for p in items)


def _names(points) -> list:
    return [p.name for p in points]


def _expr_nodes():
    """十类排序键表达式节点（单节点 + 一条嵌套组合），对四个字符串语法糖的指标位都应合法。"""
    g_mean = MetricGroupAggregate("avg_by", "g", "kills")
    return [
        MetricBinary("+", "kills", 1),
        MetricCall("abs", "kills"),
        MetricNeg("kills"),
        MetricAggregate("avg", "kills"),
        MetricQuantile("kills", 90),
        MetricWeighted("wavg", "kills", "steps"),
        g_mean,
        MetricGroupQuantile("g", "kills", 90),
        MetricGroupWeightedQuantile("g", "kills", "steps", 50),
        MetricGroupWeighted("wavg_by", "g", "kills", "steps"),
        MetricBinary("+", MetricCall("abs", "kills"), MetricBinary("-", g_mean, MetricNeg("steps"))),
    ]


def _sugar_points():
    rows = [
        ("a", "X", "com.example.lmkd", "cached", 4, 2),
        ("b", "X", "com.example.launcher", "fg", 6, 4),
        ("c", "Y", "com.android.phone", "fg", 8, 2),
        ("d", "Y", "com.example.cache", "cached", 2, 4),
        ("e", "Y", None, "none", 5, 2),
    ]
    return [
        SimpleNamespace(
            name=name,
            params={"g": g},
            summary={"name": pname, "tag": tag, "kills": kills, "steps": steps},
        )
        for name, g, pname, tag, kills, steps in rows
    ]


def _getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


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
# 7.70：四个字符串语法糖节点指标位接纳排序键表达式节点
# ---------------------------------------------------------------------------


def test_sugar_metric_expr_construct_and_validate():
    """走查 LC：纯层构造 / 校验 —— 四个字符串语法糖指标位接纳十类节点（单节点 + 嵌套）、字段 / eq / hash / frozen；非法指标位旧文案逐字不变；文本 / 模式校验顺序与文案不变；三元组 / 列表 / 映射 / 布尔组合写法等价；`normalize_where` 平铺契约不变。"""
    diff = MetricBinary("-", "kills", 1)
    nodes = _expr_nodes()
    assert len(nodes) == 11

    # 1) 四个类 × 十类节点（+ 嵌套）：节点原样保存、eq / hash 一致、frozen
    for cls in SUGAR_CLASSES:
        for node in nodes:
            obj = cls(node, "a")
            assert obj.metric is node
            assert obj == cls(node, "a")
            assert hash(obj) == hash(cls(node, "a"))
            try:
                obj.metric = "kills"
            except FrozenInstanceError:
                pass
            else:
                raise AssertionError("expected FrozenInstanceError")
        assert cls("kills", "a").metric == "kills"

    # 2) 非法指标位（非空 str 与节点之外的任何值）旧文案逐字不变
    bad_values = [
        ("", "指标名必须是非空字符串，得到 ''"),
        (b"k", "指标名必须是非空字符串，得到 b'k'"),
        (5, "指标名必须是非空字符串，得到 5"),
        (None, "指标名必须是非空字符串，得到 None"),
        ([1], "指标名必须是非空字符串，得到 [1]"),
    ]
    for cls in SUGAR_CLASSES:
        for value, message in bad_values:
            assert _val_err(lambda cls=cls, value=value: cls(value, "a")) == message
        for bad_node, name in (
            (MetricCompare("kills", ">=", 1), "MetricCompare"),
            (MetricWhere("kills", ">=", 1), "MetricWhere"),
            (MetricBetween("kills", 0, 1), "MetricBetween"),
            (MetricAll((MetricWhere("kills", ">=", 1),)), "MetricAll"),
        ):
            msg = _val_err(lambda cls=cls, bad_node=bad_node: cls(bad_node, "a"))
            assert msg.startswith("指标名必须是非空字符串，得到 ") and name in msg
        assert cls(diff, "a").metric is diff

    # 3) 文本 / 模式校验文案与顺序不变（指标位先校验）
    assert _val_err(lambda: MetricContains(diff, "")) == "语法糖条件 'contains' 的文本必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricStartswith(diff, 5)) == "语法糖条件 'startswith' 的文本必须是非空字符串，得到 5"
    assert _val_err(lambda: MetricEndswith(diff, None)) == "语法糖条件 'endswith' 的文本必须是非空字符串，得到 None"
    assert _val_err(lambda: MetricRegex(diff, "")) == "语法糖条件 'regex' 的模式必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricRegex(diff, "[")).startswith("语法糖条件 'regex' 的模式 '[' 无法编译: ")
    assert _val_err(lambda: MetricContains(5, "")) == "指标名必须是非空字符串，得到 5"
    assert _val_err(lambda: MetricRegex(5, "[")) == "指标名必须是非空字符串，得到 5"
    assert _val_err(lambda: MetricRegex(MetricBinary("+", "kills", 1), "[")).startswith(
        "语法糖条件 'regex' 的模式 '[' 无法编译: "
    )

    # 4) 三元组 / 等长 list / 映射 / 布尔组合 / 节点写法归一成同一节点
    assert normalize_filter((diff, "contains", "x")) == MetricContains(diff, "x")
    assert normalize_filter([diff, "startswith", "x"]) == MetricStartswith(diff, "x")
    assert normalize_filter({"metric": diff, "op": "endswith", "value": "x"}) == MetricEndswith(diff, "x")
    assert normalize_filter({"metric": diff, "op": "regex", "value": "^k"}) == MetricRegex(diff, "^k")
    assert normalize_filter(MetricContains(diff, "x")) == MetricContains(diff, "x")
    assert normalize_filter({"all": [(diff, "contains", "x"), ("kills", ">=", 1)]}) == MetricAll(
        (MetricContains(diff, "x"), MetricWhere("kills", ">=", 1))
    )
    assert normalize_filter({"any": [MetricStartswith(diff, "x"), {"not": (diff, "endswith", "y")}]}) == MetricAny((
        MetricStartswith(diff, "x"),
        MetricNot(MetricEndswith(diff, "y")),
    ))
    assert check_filter_expr((diff, "contains", "x")) == MetricContains(diff, "x")
    assert check_filter_expr({"metric": diff, "op": "regex", "value": "^k"}) == MetricRegex(diff, "^k")

    # 5) normalize_where 仍是平铺契约：语法糖三元组当 MetricWhere 解析 → 未知比较运算符
    assert (
        _val_err(lambda: normalize_where((diff, "contains", "x")))
        == "未知比较运算符 'contains'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert (
        _val_err(lambda: normalize_where(("kills", "regex", "^k")))
        == "未知比较运算符 'regex'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    # 非法三元组首元素仍报旧文案
    assert (
        _val_err(lambda: normalize_filter((5, "contains", "x")))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 (5, 'contains', 'x')"
    )


def test_sugar_metric_expr_normalize_fold_describe():
    """走查 LD：归一 / 折叠 / 描述 —— 对象差值 `_fold_constants_expr` 对四个语法糖调 `_fold_metric_slot`（折成 str 指标名 / 折叠节点才采纳，折成数值常量保持原节点），`fold_constants` 同口径；`describe_filter` 节点指标位按 `_describe_arith` 输出、字符串指标名输出逐字不变。"""
    diff = MetricBinary("-", "kills", 1)
    name_plus0 = MetricBinary("+", "name", 0)

    # 1) 归一折叠：折成 str 指标名
    assert normalize_filter((name_plus0, "contains", "com")) == MetricContains("name", "com")
    assert normalize_filter({"metric": name_plus0, "op": "startswith", "value": "com."}) == MetricStartswith("name", "com.")
    assert normalize_filter([MetricNeg(MetricNeg("name")), "endswith", "cache"]) == MetricEndswith("name", "cache")
    assert normalize_filter({"metric": MetricNeg(MetricNeg("name")), "op": "regex", "value": r"\.cache$"}) == MetricRegex(
        "name", r"\.cache$"
    )
    assert normalize_filter((MetricBinary("*", "name", 1), "contains", "example")) == MetricContains("name", "example")

    # 2) 折成 / 改写成表达式节点才采纳（未变化保持节点）
    assert normalize_filter(MetricRegex(MetricCall("abs", MetricNeg("kills")), "^k")) == MetricRegex(
        MetricCall("abs", "kills"), "^k"
    )
    assert normalize_filter((MetricBinary("+", "kills", 1), "contains", "x")) == MetricContains(
        MetricBinary("+", "kills", 1), "x"
    )
    assert normalize_filter((diff, "startswith", "x")) == MetricStartswith(diff, "x")

    # 3) 折成数值常量保持原节点不折（不变成 MetricContains(0.0, ...)）
    zero = MetricContains(MetricBinary("-", "kills", "kills"), "x")
    folded_zero = normalize_filter(zero)
    assert folded_zero == zero
    assert isinstance(folded_zero.metric, MetricBinary)
    assert folded_zero.metric == MetricBinary("-", "kills", "kills")
    folded_mul0 = fold_constants(MetricStartswith(MetricBinary("*", "kills", 0), "x"))
    assert isinstance(folded_mul0.metric, MetricBinary)
    assert folded_mul0.metric == MetricBinary("*", "kills", 0)

    # 4) fold_constants 同样走指标位折叠；已归一值幂等
    assert fold_constants(MetricContains(name_plus0, "com")) == MetricContains("name", "com")
    assert fold_constants(MetricStartswith(MetricNeg(MetricNeg("name")), "com")) == MetricStartswith("name", "com")
    assert fold_constants(MetricRegex(MetricCall("abs", MetricNeg("kills")), "^k")) == MetricRegex(
        MetricCall("abs", "kills"), "^k"
    )
    assert fold_constants(MetricEndswith(diff, "x")) == MetricEndswith(diff, "x")
    assert fold_constants(MetricContains("name", "com")) == MetricContains("name", "com")
    folded = normalize_filter({"all": [(name_plus0, "contains", "com"), (diff, "regex", "^k")]})
    assert normalize_filter(folded) == folded

    # 5) 描述：节点指标位走 _describe_arith；字符串指标名输出逐字不变
    assert describe_filter(MetricContains(MetricBinary("+", "kills", 1), "x")) == "(kills + 1) contains 'x'"
    assert describe_filter(MetricStartswith(MetricNeg("kills"), "x")) == "-kills startswith 'x'"
    assert describe_filter(MetricEndswith(diff, "x")) == "(kills - 1) endswith 'x'"
    assert describe_filter(MetricRegex(MetricCall("abs", "kills"), "^k")) == "abs(kills) regex '^k'"
    assert describe_filter(MetricContains(MetricGroupAggregate("avg_by", "g", "kills"), "x")) == "avg_by(g, kills) contains 'x'"
    assert describe_filter({"all": [(diff, "contains", "x"), ("steps", "<", 2)]}) == "(kills - 1) contains 'x' 且 steps < 2"
    assert describe_filter(("name", "contains", "com")) == "name contains 'com'"
    assert describe_filter(MetricRegex("name", "^cache")) == "name regex '^cache'"
    # 折成 str 指标名的节点描述与直接 str 一致
    assert describe_filter((name_plus0, "contains", "com")) == describe_filter(("name", "contains", "com"))


def test_sugar_metric_expr_eval_pure():
    """走查 LE：纯层求值 —— 合成 5 点（a/b/c/d/e，`name` 字符串指标、`tag` 字符串、`kills [4, 6, 8, 2, 5]`，e 的 name 为 None）：折成 str 指标名后走旧口径求值、None 跳过、数值表达式求成 float 报「不是字符串」、算术子式引用字符串 / None 指标报算术文案、聚合收集与求值、`compute_aggregates` 对 str / 折 str 指标位返回 `{}`、入参不变。"""
    pts = _sugar_points()
    ref_ids = _ids(pts)
    g_mean = MetricGroupAggregate("avg_by", "g", "kills")
    avg_kills = MetricAggregate("avg", "kills")

    # 1) 折成 str 指标名后按旧口径求值：字符串指标 name / tag
    assert _names(
        filter_by_metrics(pts, (MetricBinary("+", "name", 0), "contains", "example"), metric_getter=_getter)
    ) == ["a", "b", "d"]
    assert _names(
        filter_by_metrics(pts, MetricStartswith(MetricBinary("+", "name", 0), "com.android"), metric_getter=_getter)
    ) == ["c"]
    assert _names(
        filter_by_metrics(pts, MetricEndswith(MetricBinary("+", "name", 0), "launcher"), metric_getter=_getter)
    ) == ["b"]
    assert _names(
        filter_by_metrics(pts, MetricRegex(MetricBinary("+", "name", 0), r"\.cache$"), metric_getter=_getter)
    ) == ["d"]
    assert _names(
        filter_by_metrics(pts, MetricRegex(MetricNeg(MetricNeg("name")), "example"), metric_getter=_getter)
    ) == ["a", "b", "d"]
    assert _names(
        filter_by_metrics(pts, MetricContains(MetricBinary("*", "tag", 1), "cach"), metric_getter=_getter)
    ) == ["a", "d"]

    # 2) 与旧 str 写法等价；None 跳过
    assert _names(filter_by_metrics(pts, ("name", "contains", "com"), metric_getter=_getter)) == ["a", "b", "c", "d"]
    assert _names(
        filter_by_metrics(pts, (MetricBinary("+", "name", 0), "contains", "com"), metric_getter=_getter)
    ) == ["a", "b", "c", "d"]
    assert _names(
        filter_by_metrics(
            pts,
            {"all": [MetricContains(MetricBinary("+", "name", 0), "com."), MetricRegex(MetricBinary("+", "name", 0), "example")]},
            metric_getter=_getter,
        )
    ) == ["a", "b", "d"]
    assert _names(
        filter_by_metrics(
            pts,
            {"any": [MetricStartswith(MetricBinary("+", "name", 0), "com.android"), MetricEndswith(MetricBinary("+", "name", 0), "launcher")]},
            metric_getter=_getter,
        )
    ) == ["b", "c"]
    assert _names(filter_by_metrics(pts, ("name", "==", None), metric_getter=_getter)) == ["e"]
    assert _names(
        filter_by_metrics(pts, (MetricBinary("+", "name", 0), "==", None), metric_getter=_getter)
    ) == ["e"]

    # 3) 数值表达式指标位：求成 float → 「不是字符串」文案
    assert _val_err(
        lambda: filter_by_metrics(pts, MetricContains(MetricBinary("-", "kills", 1), "x"), metric_getter=_getter)
    ) == "指标 (kills - 1) 的取值 3.0 不是字符串，不能用 contains"
    assert _val_err(
        lambda: filter_by_metrics(pts, MetricStartswith(MetricBinary("+", "kills", 1), "x"), metric_getter=_getter)
    ) == "指标 (kills + 1) 的取值 5.0 不是字符串，不能用 startswith"
    assert _val_err(
        lambda: filter_by_metrics(pts, MetricEndswith(MetricNeg("kills"), "x"), metric_getter=_getter)
    ) == "指标 -kills 的取值 -4.0 不是字符串，不能用 endswith"
    assert _val_err(
        lambda: filter_by_metrics(pts, MetricRegex(MetricCall("abs", "kills"), "^k"), metric_getter=_getter)
    ) == "指标 abs(kills) 的取值 4.0 不是字符串，不能用 regex"
    assert _val_err(
        lambda: filter_by_metrics(pts, MetricRegex(MetricCall("abs", MetricNeg("kills")), "^k"), metric_getter=_getter)
    ) == "指标 abs(kills) 的取值 4.0 不是字符串，不能用 regex"

    # 4) str 指标名指向数值指标 → 旧「不是字符串」文案；折成 str 的节点同口径
    assert _val_err(
        lambda: filter_by_metrics(pts, MetricContains("kills", "4"), metric_getter=_getter)
    ) == "指标 'kills' 的取值 4 不是字符串，不能用 contains"
    assert _val_err(
        lambda: filter_by_metrics(pts, (MetricBinary("+", "kills", 0), "contains", "4"), metric_getter=_getter)
    ) == "指标 'kills' 的取值 4 不是字符串，不能用 contains"

    # 5) 算术子式引用字符串 / None 指标 → 算术求值文案（不是「不是字符串」）
    assert _val_err(
        lambda: filter_by_metrics(pts, MetricContains(MetricBinary("+", "name", 1), "com"), metric_getter=_getter)
    ) == "指标 'name' 的取值 'com.example.lmkd' 不是数值，不能用算术表达式"
    assert _val_err(
        lambda: filter_by_metrics(pts, MetricEndswith(MetricBinary("-", "name", "name"), "x"), metric_getter=_getter)
    ) == "指标 'name' 的取值 'com.example.lmkd' 不是数值，不能用算术表达式"
    assert _val_err(
        lambda: filter_by_metrics(pts[4:5], MetricContains(MetricBinary("+", "name", 1), "com"), metric_getter=_getter)
    ) == "指标 'name' 在该点为 None，不能用于算术表达式"

    # 6) 聚合收集与求值：分组聚合 / 标量聚合嵌在字符串语法糖指标位里
    node_g = MetricContains(MetricBinary("-", "kills", g_mean), "x")
    assert compute_aggregates(node_g, pts, metric_getter=_getter) == {g_mean: {"X": 5.0, "Y": 5.0}}
    assert _val_err(
        lambda: filter_by_metrics(pts, node_g, metric_getter=_getter)
    ) == "指标 (kills - avg_by(g, kills)) 的取值 -1.0 不是字符串，不能用 contains"
    node_avg = MetricRegex(MetricBinary("+", "kills", avg_kills), "^k")
    assert compute_aggregates(node_avg, pts, metric_getter=_getter) == {avg_kills: 5.0}
    assert _val_err(
        lambda: filter_by_metrics(pts, node_avg, metric_getter=_getter)
    ) == "指标 (kills + avg(kills)) 的取值 9.0 不是字符串，不能用 regex"
    assert compute_aggregates(MetricContains("name", "com"), pts, metric_getter=_getter) == {}
    assert compute_aggregates(MetricContains(MetricBinary("+", "name", 0), "com"), pts, metric_getter=_getter) == {}

    # 7) 入参不变
    assert _ids(pts) == ref_ids
    assert _names(pts) == ["a", "b", "c", "d", "e"]


def test_sugar_metric_expr_on_walkthrough_d_lmkd():
    """走查 LF：走查 D 2×2 LMKD `WhatIfResult.filter_grid`（kills [1, 0, 0, 0]、first_kill_step [2, None, None, None]）—— 不化简的表达式指标位报「不是字符串」文案（五种写法 + 四类文案）、折成 str 指标名走旧路径、None 点报算术文案、未知指标 / 未知运算符、旧写法与布尔组合不变、原网格不变。"""
    res = _walk_d_grid()
    assert res.values("kills") == [1, 0, 0, 0]
    ref_ids = _ids(res.points)
    ref_kills = list(res.values("kills"))

    # 1) 表达式指标位（不化简）→ 求成 float → 「不是字符串」文案
    assert _val_err(
        lambda: res.filter_grid((MetricBinary("+", "kills", 1), "contains", "x"))
    ) == "指标 (kills + 1) 的取值 2.0 不是字符串，不能用 contains"
    assert _val_err(
        lambda: res.filter_grid({"metric": MetricBinary("-", "kills", 1), "op": "startswith", "value": "x"})
    ) == "指标 (kills - 1) 的取值 0.0 不是字符串，不能用 startswith"
    assert _val_err(
        lambda: res.filter_grid(MetricEndswith(MetricNeg("kills"), "x"))
    ) == "指标 -kills 的取值 -1.0 不是字符串，不能用 endswith"
    assert _val_err(
        lambda: res.filter_grid([MetricBinary("+", "kills", 1), "regex", "^k"])
    ) == "指标 (kills + 1) 的取值 2.0 不是字符串，不能用 regex"
    assert _val_err(
        lambda: res.filter_grid(MetricContains(MetricBinary("+", "kills", 1), "x"))
    ) == "指标 (kills + 1) 的取值 2.0 不是字符串，不能用 contains"

    # 2) 折成 str 指标名 → 旧 str 指标路径（数值取值）
    assert _val_err(
        lambda: res.filter_grid((MetricBinary("+", "kills", 0), "contains", "1"))
    ) == "指标 'kills' 的取值 1 不是字符串，不能用 contains"
    assert _val_err(
        lambda: res.filter_grid(("kills", "startswith", "1"))
    ) == "指标 'kills' 的取值 1 不是字符串，不能用 startswith"

    # 3) 指标位为 None 的点：先筛出 kills == 0 子网格（3 点，首个点 first_kill_step 为 None）
    sub = res.filter_grid(("kills", "==", 0))
    assert len(sub.points) == 3
    assert _val_err(
        lambda: sub.filter_grid((MetricBinary("-", "first_kill_step", 1), "contains", "x"))
    ) == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"

    # 4) 未知指标 / 未知运算符
    assert _val_err(
        lambda: res.filter_grid((MetricBinary("+", "nope", 1), "contains", "x"))
    ) == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    assert _val_err(
        lambda: res.filter_grid((MetricBinary("+", "kills", 1), "bogus", 1))
    ) == "未知比较运算符 'bogus'（可选: '==', '!=', '<', '<=', '>', '>='）"

    # 5) 旧写法 / 布尔组合不变；原网格不变
    kept = res.filter_grid({"all": [("kills", "==", 0), ("reclaimed_file_kb", ">=", 700)]})
    assert len(kept.points) == 2
    assert list(kept.values("kills")) == [0, 0]
    old_kept = res.filter_grid(("kills", ">=", 1))
    assert len(old_kept.points) == 1 and list(old_kept.values("kills")) == [1]
    assert len(res.points) == 4 and _ids(res.points) == ref_ids and list(res.values("kills")) == ref_kills


def test_sugar_metric_expr_on_walkthrough_o_memcg():
    """走查 LG：走查 O memcg 3×2 `MemcgWhatIfResult.filter_grid`（free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]、group.bg.high_kb 三档）—— 不化简的表达式指标位报「不是字符串」文案、折成 str 指标名走旧路径、分组聚合嵌在指标位（按轴取组值后求成 float）、子网格 / 原网格不变。"""
    res = _walk_o_grid()
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    ref_ids = _ids(res.points)
    ref_free = list(res.values("free_kb"))
    g_axis = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")

    # 1) 不化简的表达式指标位 → float → 「不是字符串」
    assert _val_err(
        lambda: res.filter_grid((MetricBinary("-", "free_kb", 1), "startswith", "x"))
    ) == "指标 (free_kb - 1) 的取值 2699.0 不是字符串，不能用 startswith"
    assert _val_err(
        lambda: res.filter_grid({"metric": MetricBinary("+", "free_kb", 1), "op": "endswith", "value": "x"})
    ) == "指标 (free_kb + 1) 的取值 2701.0 不是字符串，不能用 endswith"
    assert _val_err(
        lambda: res.filter_grid(MetricRegex(MetricNeg("free_kb"), "^2"))
    ) == "指标 -free_kb 的取值 -2700.0 不是字符串，不能用 regex"

    # 2) 折成 str 指标名 → 旧路径
    assert _val_err(
        lambda: res.filter_grid((MetricBinary("+", "free_kb", 0), "contains", "2"))
    ) == "指标 'free_kb' 的取值 2700 不是字符串，不能用 contains"
    assert _val_err(
        lambda: res.filter_grid(("free_kb", "regex", "^2"))
    ) == "指标 'free_kb' 的取值 2700 不是字符串，不能用 regex"

    # 3) 分组聚合嵌在指标位：compute_aggregates 收集 + 逐点按轴取组值后求成 float
    node = MetricContains(MetricBinary("-", "free_kb", g_axis), "x")
    assert _val_err(
        lambda: res.filter_grid(node)
    ) == "指标 (free_kb - avg_by(group.bg.high_kb, free_kb)) 的取值 0.0 不是字符串，不能用 contains"

    # 4) 旧 str 过滤（子网格 4 点）；原网格不变
    sub = res.filter_grid(("free_kb", ">=", 2900))
    assert list(sub.values("free_kb")) == [2_900, 3_350, 2_900, 3_200]
    assert len(res.points) == 6 and _ids(res.points) == ref_ids and list(res.values("free_kb")) == ref_free
