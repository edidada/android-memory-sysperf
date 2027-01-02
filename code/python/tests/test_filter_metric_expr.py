"""过滤表达式叶子谓词指标位接纳表达式节点自测（7.68；knowledge/04 第 4.53 节）。

7.41 ~ 7.67 把 `memcg_global_filter` 的过滤表达式 DSL 扩到「语法糖 / 布尔组合 / 算术 / 函数 / 聚合 / 分位 / 加权 /
分组聚合 / 多轴 / 排序键表达式」，但叶子谓词 `MetricWhere.metric` 与 `MetricBetween.metric` 的指标位仍只收非空
`str` 指标名（`MetricCompare` 两侧早已接受表达式节点）。7.68 把这两个叶子谓词的指标位放宽为「非空 `str` 或十类排序键
表达式节点」（`MetricBinary` / `MetricCall` / `MetricNeg` / `MetricAggregate` / `MetricQuantile` / `MetricWeighted` /
`MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`，可任意嵌套）：
新增私有助手 `_is_metric_expr` / `_metric_label` / `_is_triple_metric` / `_check_between_metric` / `_fold_metric_slot` /
`_predicate_actual`；求值期节点走 `_arith_value` 逐点求成 `float` 再交 `metric_matches` / `sugar_matches`；归一时指标位
自动折叠 / 化简（折成数值常量时保持原节点不折）；三元组 / 映射写法首元素同步放宽；六个 `filter_grid` 一行不改即受益。
`str` 指标名的旧文案与校验顺序逐字不变（`MetricWhere("", ...)` / `MetricWhere(5, ...)` / `MetricWhere(b"k", ...)` /
`normalize_where((1, ">=", 2))` 等）。

走查 KT ~ KW：
- KT 纯层构造 / 校验：`MetricWhere` / `MetricBetween` 指标位接受十类节点（单节点与嵌套）、字段 / eq / hash / frozen；
  非法指标位（`""` / `b"k"` / `5` / `None` / `[1]` / `MetricCompare` / `MetricBetween` / 嵌套 `MetricWhere`）旧文案逐字不变；
  op / NaN / None / bool 阈值校验顺序不变，报错文案里的指标名对节点写成 `_describe_arith` 文本（`指标条件 (kills + 1) 的
  阈值不能是 NaN`、`比较运算符 '>=' 需要非 None 阈值（指标 (kills + 1) 得到 None）`、`bool 阈值 True 只支持 == / !=（指标
  (kills + 1) 用了 '>='）`）；`MetricBetween` 指标位走 `_check_between_metric`（`""` / `5` / `None` / `MetricCompare` 旧文案）
  与 4 条区间文案；四个字符串语法糖节点在 7.68 时仍只收非空 `str`（节点报 `指标名必须是非空字符串，得到 MetricBinary(...)`）——
  7.70 起改为接纳表达式节点（见 `tests/test_filter_sugar_metric_expr.py`），本文件对应三处断言同步更新为折叠 / 求值报错口径；
- KT 归一 / 描述 / 折叠：节点 / 三元组 / 等长 list / 映射 / `all` / `not` / 序列写法归一成同一棵树（`between` 的 value
  仍是二元组）；`between` 的 value 形态报错先于 / 后于指标位校验的顺序与旧版一致；`describe_filter` / `describe_where`
  对节点得 `(kills + 1) >= 2`、`(kills - 1) between [0, 2]`、`avg_by(g, kills) >= 4`，字符串指标名输出不变；`fold_constants`
  指标位化简（`kills * 1` → `"kills"`、`0 + kills` → `"kills"`、`-(-kills)` → `"kills"`、`kills * -1` → `MetricNeg("kills")`、
  `abs(kills * -1)` → `abs(kills)`、`avg(kills * 1)` → `avg(kills)`、`avg_by(g, kills + 0)` → `avg_by(g, kills)`），折成数值常量
  （`kills - kills`、`kills * 0`、`kills ** 0`）保持原节点不折，未变化返回原对象；
- KU 纯层求值与 `filter_by_metrics`：合成 4 点（`a(X,1) kills 2 / b(X,1) 4 / c(Y,2) 10 / d(Y,2) 8`，`steps 3/1/2/6`）——
  `metric_matches` / `sugar_matches` 直接调用（`== None` / `!= None` / bool 阈值 / 不可比较 / `NaN` / 非数值）；节点指标位
  过滤（`kills + 1 >= 4`、`between [5, 9]`、`kills - avg_by(g, kills)`、`avg_by(g, kills) >= 4`、`avg_by(h, steps) == 4`）；
  `compute_aggregates` 收集指标位里的聚合节点（`{G: {'X': 3.0, 'Y': 9.0}}`、嵌套 `avg(G) == 6.0`、`str` 指标位 `{}`）；
  聚合只在指标位里算一次（4 点取数次数 8 = 聚合 4 + 逐点 4）；`all` / `any` 短路（表达式为真 / 假后不再取未知指标）；
  报错透传（`kills` 为 `None`、未知指标）；`_eval_node` 无 `aggregates` / 无 `axis_getter` 上下文文案；
- KV 走查 D 2×2 LMKD `WhatIfResult.filter_grid`（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、
  `backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`）：`reclaimed - kills >= 700` → P2 / P3、
  `between [599, 600]` → P0 / P1（闭区间命中端点 599 = 600 - 1）、五种写法等价、`not`、`all` 组合、指标位分组聚合
  `backpressure_steps - avg_by(THRASH, backpressure_steps)`（`[1, 1, 1, 1]`，`>= 0` → P2 / P3）、指标位跨点聚合
  `reclaimed_file_kb - avg(reclaimed_file_kb) >= 0` → P2 / P3、`first_kill_step` 为 `None` 报算术文案、空结果文案
  `按指标条件 (backpressure_steps - avg_by(lmkd.thrashing_limit, backpressure_steps)) >= 2 过滤后没有任何点（当前网格共 4 个点）`、
  字符串语法糖指标位 7.70 起接纳节点（节点求值报非字符串文案）、未知运算符 / 未知指标、旧 `str` 条件不变、原网格不变；
- KW 整机联动 CP 2×2 `MemcgGlobalWhatIfResult.filter_grid`（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、
  `first_under_min_step [None, 1, 1, 1]`）：`lmkd_kills + lmkd_blocked_steps >= 4` → 后三点、
  `lmkd_blocked_steps - avg_by(MIN_ADJ, lmkd_blocked_steps) between [0, 0]`（`[-1, 1, 0, 0]`）→ `(850, 0)` / `(850, 1000)`、
  `lmkd_kills - avg(lmkd_kills) >= 0` → `(800, 0)` / `(800, 1000)`、`criteria={MIN_ADJ: 850}` 叠加、`first_under_min_step`
  为 `None` 报算术文案、空结果文案 `按指标条件 (lmkd_kills + lmkd_blocked_steps) >= 9 过滤后没有任何点（当前子网格共 4 个点）`、
  旧 `str` 条件不变、原网格不变。
"""
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

import sysperf.cost_benefit as cost_benefit_mod
import sysperf.lmkd_whatif as lmkd_whatif_mod
import sysperf.memcg_cost_benefit as memcg_cost_benefit_mod
import sysperf.memcg_global_cost_benefit as memcg_global_cost_benefit_mod
import sysperf.memcg_global_filter as mgf
import sysperf.memcg_global_whatif as memcg_global_whatif_mod
import sysperf.memcg_whatif as memcg_whatif_mod
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfResult, run_grid
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig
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
    describe_where,
    filter_by_metrics,
    fold_constants,
    metric_matches,
    normalize_filter,
    normalize_where,
    sugar_matches,
)
from sysperf.memcg_global_whatif import (
    MemcgGlobalWhatIfResult,
    run_memcg_global_grid,
)
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"

SIX_MODULES = (
    lmkd_whatif_mod,
    memcg_whatif_mod,
    cost_benefit_mod,
    memcg_cost_benefit_mod,
    memcg_global_whatif_mod,
    memcg_global_cost_benefit_mod,
)


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(points) -> tuple:
    return tuple(id(p) for p in points)


def _names(points) -> tuple:
    return tuple(p.name for p in points)


# ---------------------------------------------------------------------------
# 真实网格夹具（与 test_filter_sugar 同口径）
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
    """走查 D 2×2 网格 4 点：`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`。"""
    return run_grid(_lmkd_base_config(), _lmkd_factory, LMKD_STEPS, LMKD_AXES, free_kb=600)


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
    """走查 CP 2×2 网格：min_adj [800, 850] × kill_timeout_ms [0, 1000]。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _cp_params(res):
    return [(p.params[MIN_ADJ], p.params[TIMEOUT]) for p in res.points]


# ---------------------------------------------------------------------------
# 合成点（纯层）
# ---------------------------------------------------------------------------


def _synth_points():
    """4 点：a(X,1) kills 2 steps 3 / b(X,1) 4 / 1 / c(Y,2) 10 / 2 / d(Y,2) 8 / 6。"""
    rows = [
        ("a", "X", 1, {"kills": 2, "steps": 3}),
        ("b", "X", 1, {"kills": 4, "steps": 1}),
        ("c", "Y", 2, {"kills": 10, "steps": 2}),
        ("d", "Y", 2, {"kills": 8, "steps": 6}),
    ]
    return [
        SimpleNamespace(name=n, params={"g": g, "h": h}, summary=s)
        for n, g, h, s in rows
    ]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# KT：构造 / 校验
# ---------------------------------------------------------------------------


def test_metric_expr_construction_and_validation():
    """走查 KT（上）：`MetricWhere` / `MetricBetween` 指标位接受十类节点，非法值与旧文案逐字不变。"""
    node = MetricBinary("+", "kills", 1)
    diff = MetricBinary("-", "kills", 1)
    G = MetricGroupAggregate("avg_by", "g", "kills")

    # 1) 六个模块导出同一组节点类
    for mod in SIX_MODULES:
        assert mod.MetricWhere is MetricWhere
        assert mod.MetricBetween is MetricBetween

    # 2) 构造 / 字段 / eq / hash / frozen
    cond = MetricWhere(node, ">=", 2)
    assert cond.metric is node and cond.op == ">=" and cond.value == 2
    assert cond == MetricWhere(MetricBinary("+", "kills", 1), ">=", 2)
    assert hash(cond) == hash(MetricWhere(MetricBinary("+", "kills", 1), ">=", 2))
    assert cond != MetricWhere(MetricBinary("+", "kills", 2), ">=", 2)
    assert cond != MetricWhere("kills", ">=", 2)
    with pytest.raises(FrozenInstanceError):
        cond.op = "<"

    rng = MetricBetween(diff, 0, 2)
    assert rng.metric is diff and rng.low == 0 and rng.high == 2
    assert rng == MetricBetween(MetricBinary("-", "kills", 1), 0, 2)
    assert MetricBetween(node, None, 3).low is None
    assert MetricBetween(node, 2, None).high is None
    assert MetricBetween(diff, 2, 2).low == 2
    with pytest.raises(FrozenInstanceError):
        rng.low = 1

    # 3) 十类表达式节点全部可作指标位（单节点）
    accepted = (
        MetricBinary("+", "kills", 1),
        MetricCall("abs", "kills"),
        MetricNeg("kills"),
        MetricAggregate("avg", "kills"),
        MetricQuantile("kills", 90),
        MetricWeighted("wavg", "kills", "steps"),
        MetricGroupAggregate("avg_by", "g", "kills"),
        MetricGroupQuantile("g", "kills", 90),
        MetricGroupWeightedQuantile("g", "kills", "steps", 50),
        MetricGroupWeighted("wavg_by", "g", "kills", "steps"),
    )
    assert len(accepted) == 10
    for item in accepted:
        assert MetricWhere(item, ">=", 1).metric is item
        assert MetricBetween(item, 0, 1).metric is item
    assert MetricWhere(MetricGroupQuantile("g", "kills", 90), ">=", 5).op == ">="
    assert MetricWhere(MetricGroupWeightedQuantile("g", "kills", "steps", 50), ">=", 1).op == ">="
    assert MetricWhere(MetricWeighted("wavg", "kills", "steps"), ">=", 1).op == ">="
    assert MetricWhere(MetricQuantile("kills", 90), ">=", 5).op == ">="
    # 可任意嵌套
    nested = MetricCall(
        "clamp",
        MetricBinary("-", "kills", MetricGroupAggregate("avg_by", "g", "kills")),
        MetricNeg(MetricCall("abs", MetricBinary("/", MetricAggregate("avg", "kills"), 2))),
        10,
    )
    assert MetricWhere(nested, ">=", 0).metric is nested
    assert MetricBetween(nested, None, 0).metric is nested
    assert MetricWhere(MetricNeg(MetricNeg("kills")), ">=", 0).metric is not None

    # 4) MetricWhere 指标位校验：非法值与旧文案逐字不变
    assert _val_err(lambda: MetricWhere("", ">=", 1)) == "指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricWhere(b"k", ">=", 1)) == "指标名必须是非空字符串，得到 b'k'"
    assert _val_err(lambda: MetricWhere(5, ">=", 1)) == "指标名必须是非空字符串，得到 5"
    assert _val_err(lambda: MetricWhere(None, ">=", 1)) == "指标名必须是非空字符串，得到 None"
    assert _val_err(lambda: MetricWhere([1], ">=", 1)) == "指标名必须是非空字符串，得到 [1]"
    msg = _val_err(lambda: MetricWhere(MetricCompare("kills", ">=", 1), ">=", 1))
    assert msg.startswith("指标名必须是非空字符串，得到 ") and "MetricCompare" in msg
    msg = _val_err(lambda: MetricWhere(MetricBetween("kills", 0, 2), ">=", 1))
    assert msg.startswith("指标名必须是非空字符串，得到 ") and "MetricBetween" in msg
    msg = _val_err(lambda: MetricWhere(MetricWhere("kills", ">=", 1), ">=", 1))
    assert msg.startswith("指标名必须是非空字符串，得到 ")
    msg = _val_err(lambda: MetricWhere(MetricAll((MetricWhere("kills", ">=", 1),)), ">=", 1))
    assert msg.startswith("指标名必须是非空字符串，得到 ")

    # 5) op / NaN / None / bool 校验顺序不变，节点指标位的文案用 _describe_arith 文本
    assert (
        _val_err(lambda: MetricWhere(node, "bogus", 1))
        == "未知比较运算符 'bogus'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert _val_err(lambda: MetricWhere(node, ">=", float("nan"))) == "指标条件 (kills + 1) 的阈值不能是 NaN"
    assert (
        _val_err(lambda: MetricWhere(node, ">=", None))
        == "比较运算符 '>=' 需要非 None 阈值（指标 (kills + 1) 得到 None）"
    )
    assert (
        _val_err(lambda: MetricWhere(node, ">=", True))
        == "bool 阈值 True 只支持 == / !=（指标 (kills + 1) 用了 '>='）"
    )
    assert _val_err(lambda: MetricWhere(G, ">=", float("nan"))) == "指标条件 avg_by(g, kills) 的阈值不能是 NaN"
    assert (
        _val_err(lambda: MetricWhere(G, "<", None))
        == "比较运算符 '<' 需要非 None 阈值（指标 avg_by(g, kills) 得到 None）"
    )
    assert (
        _val_err(lambda: MetricWhere(G, ">=", False))
        == "bool 阈值 False 只支持 == / !=（指标 avg_by(g, kills) 用了 '>='）"
    )
    assert (
        _val_err(lambda: MetricWhere(MetricNeg("kills"), ">=", float("nan")))
        == "指标条件 -kills 的阈值不能是 NaN"
    )
    # 校验顺序：指标位先于 op 先于阈值
    assert _val_err(lambda: MetricWhere(b"k", "bogus", float("nan"))) == "指标名必须是非空字符串，得到 b'k'"
    assert (
        _val_err(lambda: MetricWhere(node, "bogus", float("nan")))
        == "未知比较运算符 'bogus'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert MetricWhere(node, "==", None).value is None
    assert MetricWhere(node, "==", True).value is True
    assert MetricWhere(node, "!=", False).value is False

    # 6) MetricBetween 指标位与区间阈值文案
    assert _val_err(lambda: MetricBetween("", 1, 3)) == "指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricBetween(5, 1, 3)) == "指标名必须是非空字符串，得到 5"
    assert _val_err(lambda: MetricBetween(None, 1, 3)) == "指标名必须是非空字符串，得到 None"
    assert _val_err(lambda: MetricBetween(5, "x", 1)) == "指标名必须是非空字符串，得到 5"
    msg = _val_err(lambda: MetricBetween(MetricCompare("kills", ">=", 1), 1, 3))
    assert msg.startswith("指标名必须是非空字符串，得到 ") and "MetricCompare" in msg
    assert (
        _val_err(lambda: MetricBetween(diff, "x", 1))
        == "指标条件 (kills - 1) 的区间阈值必须是数值或 None，得到 'x'"
    )
    assert (
        _val_err(lambda: MetricBetween(diff, True, 1))
        == "指标条件 (kills - 1) 的区间阈值必须是数值或 None，得到 True"
    )
    assert _val_err(lambda: MetricBetween(diff, float("nan"), 1)) == "指标条件 (kills - 1) 的区间阈值不能是 NaN"
    assert _val_err(lambda: MetricBetween(diff, 1, float("nan"))) == "指标条件 (kills - 1) 的区间阈值不能是 NaN"
    assert (
        _val_err(lambda: MetricBetween(diff, None, None))
        == "区间条件至少需要下界或上界之一（指标 (kills - 1) 得到 (None, None)）"
    )
    assert _val_err(lambda: MetricBetween(diff, 3, 1)) == "区间条件 (kills - 1) 的下界 3 不能大于上界 1"
    assert MetricBetween(diff, -1.5, 2.5).high == 2.5

    # 7) 四个字符串语法糖的指标位 7.70 起接纳表达式节点（非法值旧文案不变）
    for cls in (MetricContains, MetricStartswith, MetricEndswith, MetricRegex):
        assert cls(diff, "a").metric is diff
        assert _val_err(lambda cls=cls: cls("", "a")) == "指标名必须是非空字符串，得到 ''"
        assert _val_err(lambda cls=cls: cls(5, "a")) == "指标名必须是非空字符串，得到 5"
        msg = _val_err(lambda cls=cls: cls(MetricCompare("kills", ">=", 1), "a"))
        assert msg.startswith("指标名必须是非空字符串，得到 ") and "MetricCompare" in msg
        assert cls(G, "a").metric is G
        assert cls("kills", "a").metric == "kills"


# ---------------------------------------------------------------------------
# KT：归一 / 描述 / 折叠
# ---------------------------------------------------------------------------


def test_metric_expr_normalize_describe_fold():
    """走查 KT（下）：三元组 / 映射 / 序列写法归一、描述文案、指标位常量折叠与代数化简。"""
    node = MetricBinary("+", "kills", 1)
    diff = MetricBinary("-", "kills", 1)
    G = MetricGroupAggregate("avg_by", "g", "kills")

    # 1) 四种写法等价 + 幂等
    ref = MetricWhere(node, ">=", 2)
    assert normalize_filter(ref) is ref
    assert normalize_filter((node, ">=", 2)) == ref
    assert normalize_filter([node, ">=", 2]) == ref
    assert normalize_filter({"metric": node, "op": ">=", "value": 2}) == ref
    assert normalize_filter({"all": [(node, ">=", 2)]}) == MetricAll((ref,))
    assert normalize_filter([(node, ">=", 2)]) == ref
    assert normalize_filter((node, ">=", 2)) is not ref
    assert normalize_filter({"not": (node, ">=", 2)}) == MetricNot(ref)
    assert normalize_filter({"any": [(node, ">=", 2), ("steps", "<", 2)]}) == MetricAny(
        (ref, MetricWhere("steps", "<", 2))
    )
    assert check_filter_expr(ref) == ref
    assert check_filter_expr((node, ">=", 2)) == ref
    assert check_filter_expr({"metric": node, "op": ">=", "value": 2}) == ref

    assert normalize_where(ref) == (ref,)
    assert normalize_where((node, ">=", 2)) == (ref,)
    assert normalize_where([node, ">=", 2]) == (ref,)
    assert normalize_where({"metric": node, "op": ">=", "value": 2}) == (ref,)
    assert normalize_where([ref, (node, "<", 5)]) == (ref, MetricWhere(node, "<", 5))
    assert normalize_where((diff, ">=", 2)) == (MetricWhere(diff, ">=", 2),)

    # 2) between 三元组 / 映射 / 序列（value 为二元组或二元 list）
    b_ref = MetricBetween(diff, 0, 2)
    assert normalize_filter(b_ref) is b_ref
    assert normalize_filter((diff, "between", (0, 2))) == b_ref
    assert normalize_filter((diff, "between", [0, 2])) == b_ref
    assert normalize_filter([diff, "between", [0, 2]]) == b_ref
    assert normalize_filter({"metric": diff, "op": "between", "value": (0, 2)}) == b_ref
    assert normalize_filter([(diff, "between", (0, 2))]) == b_ref
    assert check_filter_expr({"metric": diff, "op": "between", "value": [0, 2]}) == b_ref
    assert normalize_filter(
        {"any": [{"metric": diff, "op": "between", "value": [0, 2]}, (node, ">=", 1)]}
    ) == MetricAny((b_ref, MetricWhere(node, ">=", 1)))

    # 3) 归一报错：与旧版逐字一致（value 形态报错 / 语法糖 / 三元组）
    assert (
        _val_err(lambda: normalize_filter((diff, "between", 5)))
        == "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 5"
    )
    assert (
        _val_err(lambda: normalize_filter({"metric": diff, "op": "between", "value": "x"}))
        == "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 'x'"
    )
    assert (
        _val_err(lambda: normalize_filter((diff, "between", (1, 2, 3))))
        == "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 (1, 2, 3)"
    )
    # 7.70：字符串语法糖指标位接纳节点（kills - 1 不化简，保持节点），非法首元素仍报旧文案
    assert normalize_filter((diff, "contains", "x")) == MetricContains(diff, "x")
    assert normalize_filter({"metric": diff, "op": "regex", "value": "^k"}) == MetricRegex(diff, "^k")
    assert (
        _val_err(lambda: normalize_filter((5, "contains", "x")))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 (5, 'contains', 'x')"
    )
    assert (
        _val_err(lambda: normalize_filter((diff, "bogus", 1)))
        == "未知比较运算符 'bogus'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert (
        _val_err(lambda: normalize_where((1, ">=", 2)))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 (1, '>=', 2)"
    )
    assert (
        _val_err(lambda: normalize_filter((1, ">=", 2)))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 (1, '>=', 2)"
    )
    assert (
        _val_err(lambda: normalize_filter((b"k", ">=", 2)))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 (b'k', '>=', 2)"
    )
    assert (
        _val_err(lambda: normalize_where((diff, ">=")))
        == "指标条件元组必须是 (metric, op, value) 三元组，得到 (MetricBinary(op='-', left='kills', right=1), '>=')"
    )

    # 4) 描述：节点指标位用 _describe_arith 文本；字符串指标名输出不变
    assert describe_filter(MetricWhere(node, ">=", 2)) == "(kills + 1) >= 2"
    assert describe_filter(MetricBetween(diff, 0, 2)) == "(kills - 1) between [0, 2]"
    assert describe_filter(MetricWhere(G, ">=", 4)) == "avg_by(g, kills) >= 4"
    assert describe_filter(MetricBetween(G, -1, 1)) == "avg_by(g, kills) between [-1, 1]"
    assert describe_filter(MetricWhere(MetricNeg("kills"), "<=", -2)) == "-kills <= -2"
    assert (
        describe_filter(MetricWhere(MetricCall("abs", MetricBinary("-", "kills", 1)), ">=", 2))
        == "abs((kills - 1)) >= 2"
    )
    assert describe_filter(MetricWhere("kills", ">=", 1)) == "kills >= 1"
    assert describe_filter(MetricBetween("kills", 0, 1)) == "kills between [0, 1]"
    assert describe_filter(
        MetricWhere(MetricGroupWeightedQuantile("g", "kills", "steps", 50), ">=", 1)
    ) == "wquantile_by(g, kills, steps, 50) >= 1"
    child1 = MetricWhere(node, ">=", 2)
    child2 = MetricWhere("steps", "<", 2)
    assert describe_filter((child1, child2)) == "(kills + 1) >= 2 且 steps < 2"
    assert describe_where(normalize_where([child1, child2])) == "(kills + 1) >= 2 且 steps < 2"
    assert describe_filter({"not": (node, "between", (0, 1))}) == "非((kills + 1) between [0, 1])"
    assert describe_filter({"any": [(node, ">=", 2), ("steps", "<", 2)]}) == "(kills + 1) >= 2 或 steps < 2"
    assert describe_filter(None) == "（空）"

    # 5) 折叠：指标位化简 / 常量折叠 / 折成常量保持原节点
    assert fold_constants(MetricWhere(MetricBinary("*", "kills", 1), ">=", 2)) == MetricWhere("kills", ">=", 2)
    assert fold_constants(MetricWhere(MetricBinary("+", "kills", 0), ">=", 2)).metric == "kills"
    assert fold_constants(MetricBetween(MetricNeg(MetricNeg("kills")), 0, 2)) == MetricBetween("kills", 0, 2)
    assert fold_constants(MetricWhere(MetricBinary("*", "kills", -1), ">=", -2)) == MetricWhere(
        MetricNeg("kills"), ">=", -2
    )
    assert fold_constants(
        MetricWhere(MetricCall("abs", MetricBinary("*", "kills", -1)), ">=", 1)
    ) == MetricWhere(MetricCall("abs", "kills"), ">=", 1)
    assert fold_constants(
        MetricWhere(MetricAggregate("avg", MetricBinary("*", "kills", 1)), ">=", 3)
    ) == MetricWhere(MetricAggregate("avg", "kills"), ">=", 3)
    assert fold_constants(
        MetricWhere(MetricGroupAggregate("avg_by", "g", MetricBinary("+", "kills", 0)), ">=", 3)
    ) == MetricWhere(MetricGroupAggregate("avg_by", "g", "kills"), ">=", 3)
    assert fold_constants(
        MetricBetween(MetricBinary("/", MetricBinary("*", "kills", 1), 1), 0, 2)
    ) == MetricBetween("kills", 0, 2)

    zero = MetricWhere(MetricBinary("-", "kills", "kills"), ">=", 0)
    assert fold_constants(zero) is zero
    assert normalize_filter(zero) is zero
    mul0 = MetricWhere(MetricBinary("*", "kills", 0), ">=", 0)
    assert fold_constants(mul0) is mul0
    pow0 = MetricBetween(MetricBinary("**", "kills", 0), 1, 1)
    assert fold_constants(pow0) is pow0

    same = MetricWhere(node, ">=", 2)
    assert fold_constants(same) is same
    folded = fold_constants(MetricWhere(MetricBinary("*", "kills", 1), ">=", 2))
    assert folded == MetricWhere("kills", ">=", 2)
    assert fold_constants(folded) is folded

    assert normalize_filter(
        {
            "all": [
                MetricWhere(MetricBinary("+", "kills", 0), ">=", 1),
                MetricBetween(MetricBinary("*", "steps", 1), 0, 2),
            ]
        }
    ) == MetricAll((MetricWhere("kills", ">=", 1), MetricBetween("steps", 0, 2)))


# ---------------------------------------------------------------------------
# KU：纯层求值 / filter_by_metrics
# ---------------------------------------------------------------------------


def test_metric_expr_eval_and_filter_by_metrics():
    """走查 KU：`metric_matches` / `sugar_matches` / `filter_by_metrics` / `compute_aggregates` 纯层行为。"""
    node = MetricBinary("+", "kills", 1)
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "steps")
    diff = MetricBinary("-", "kills", G)

    # 1) metric_matches（节点指标位：actual 为 float）
    assert metric_matches(3.0, MetricWhere(node, ">=", 3)) is True
    assert metric_matches(2.0, MetricWhere(node, ">=", 3)) is False
    assert metric_matches(3.0, MetricWhere(node, "==", None)) is False
    assert metric_matches(3.0, MetricWhere(node, "!=", None)) is True
    assert metric_matches(True, MetricWhere(G, "==", True)) is True
    assert (
        _val_err(lambda: metric_matches(3.0, MetricWhere(node, "==", True)))
        == "指标 (kills + 1) 的阈值 True 是 bool，但取值 3.0 不是 bool"
    )
    assert (
        _val_err(lambda: metric_matches("x", MetricWhere(node, ">=", 1)))
        == "指标 (kills + 1) 的取值 'x' 与阈值 1 无法比较（>=）"
    )

    # 2) sugar_matches（节点指标位）
    assert sugar_matches(1.5, MetricBetween(G, 0, 2)) is True
    assert sugar_matches(2.5, MetricBetween(G, 0, 2)) is False
    assert sugar_matches(None, MetricBetween(G, 0, 2)) is False
    assert sugar_matches(float("nan"), MetricBetween(G, 0, 2)) is False
    assert (
        _val_err(lambda: sugar_matches(True, MetricBetween(G, 0, 2)))
        == "指标 avg_by(g, kills) 的取值 True 是 bool，不能用于 between 区间比较"
    )
    assert (
        _val_err(lambda: sugar_matches("x", MetricBetween(G, 0, 2)))
        == "指标 avg_by(g, kills) 的取值 'x' 不是数值，不能用 between"
    )
    assert sugar_matches(1.5, MetricBetween(MetricBinary("-", "kills", 1), 0, 2)) is True
    assert sugar_matches(1.5, MetricBetween(MetricBinary("-", "kills", 1), 0, None)) is True
    assert sugar_matches(1.5, MetricBetween(MetricBinary("-", "kills", 1), None, 1.0)) is False

    # 3) filter_by_metrics：合成 4 点
    pts = _synth_points()
    getter = _synth_getter
    assert [p.summary["kills"] for p in pts] == [2, 4, 10, 8]
    assert [p.summary["steps"] for p in pts] == [3, 1, 2, 6]
    assert _names(filter_by_metrics(pts, MetricWhere(node, ">=", 4), metric_getter=getter)) == ("b", "c", "d")
    assert _names(filter_by_metrics(pts, (node, ">=", 4), metric_getter=getter)) == ("b", "c", "d")
    assert _names(
        filter_by_metrics(pts, {"metric": node, "op": "between", "value": (5, 9)}, metric_getter=getter)
    ) == ("b", "d")
    assert _names(filter_by_metrics(pts, MetricBetween(diff, 1, 1), metric_getter=getter)) == ("b", "c")
    assert _names(filter_by_metrics(pts, MetricWhere(diff, ">=", 0), metric_getter=getter)) == ("b", "c")
    assert _names(filter_by_metrics(pts, MetricWhere(G, ">=", 3), metric_getter=getter)) == ("a", "b", "c", "d")
    assert _names(filter_by_metrics(pts, MetricWhere(G, ">=", 4), metric_getter=getter)) == ("c", "d")
    assert _names(filter_by_metrics(pts, (G, ">=", 4), metric_getter=getter)) == ("c", "d")
    assert _names(
        filter_by_metrics(pts, {"metric": H, "op": "==", "value": 4}, metric_getter=getter)
    ) == ("c", "d")
    assert filter_by_metrics(pts, MetricWhere(node, ">=", 100), metric_getter=getter) == ()

    # 4) compute_aggregates 收集指标位里的聚合节点（含嵌套）
    OUTER = MetricAggregate("avg", G)
    nest = MetricWhere(MetricBinary("-", "kills", OUTER), ">=", 0)
    assert compute_aggregates(nest, pts, metric_getter=getter) == {G: {"X": 3.0, "Y": 9.0}, OUTER: 6.0}
    assert _names(filter_by_metrics(pts, nest, metric_getter=getter)) == ("c", "d")
    assert compute_aggregates(MetricBetween(G, 0, 100), pts, metric_getter=getter) == {
        G: {"X": 3.0, "Y": 9.0}
    }
    assert compute_aggregates(MetricWhere("kills", ">=", 1), pts, metric_getter=getter) == {}
    assert compute_aggregates(MetricBetween("kills", 0, 100), pts, metric_getter=getter) == {}

    # 5) 指标位里的聚合只在候选点集上算一次（4 点取数次数 = 聚合 4 + 逐点 4）
    calls = []

    def counting(point, metric):
        calls.append(metric)
        return getter(point, metric)

    assert _names(
        filter_by_metrics(pts, MetricWhere(MetricBinary("-", "kills", G), ">=", 0), metric_getter=counting)
    ) == ("b", "c")
    assert calls.count("kills") == 8

    # 6) 短路：表达式节点谓词同样按 all / any 短路（不再求值后续分支的未知指标）
    calls2 = []

    def recording(point, metric):
        calls2.append(metric)
        return getter(point, metric)

    assert _names(
        filter_by_metrics(
            [pts[1]], MetricAny((MetricWhere(node, ">=", 4), MetricWhere("bogus", ">=", 1))), metric_getter=recording
        )
    ) == ("b",)
    assert calls2 == ["kills"]

    calls3 = []

    def recording3(point, metric):
        calls3.append(metric)
        return getter(point, metric)

    assert (
        filter_by_metrics(
            [pts[0]], MetricAll((MetricWhere(node, "<", 0), MetricWhere("bogus", ">=", 1))), metric_getter=recording3
        )
        == ()
    )
    assert calls3 == ["kills"]

    # 7) 报错透传：None 取值 / 未知指标 / 无聚合上下文 / 无分组轴上下文
    z = SimpleNamespace(name="z", params={"g": "X", "h": 1}, summary={"kills": None, "steps": 1})
    assert (
        _val_err(
            lambda: filter_by_metrics([z], MetricWhere(MetricBinary("+", "kills", 1), ">=", 1), metric_getter=getter)
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: filter_by_metrics([pts[0]], MetricWhere(MetricBinary("+", "bogus", 1), ">=", 1), metric_getter=getter))
        == "未知指标 'bogus'"
    )
    plain_avg = MetricAggregate("avg", "kills")
    assert (
        _val_err(lambda: mgf._eval_node(MetricWhere(plain_avg, ">=", 1), pts[0], getter, None, None))
        == "聚合函数 avg(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert (
        _val_err(lambda: mgf._eval_node(MetricWhere(G, ">=", 1), pts[0], getter, None, None))
        == "分组聚合 avg_by(g, kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert (
        _val_err(lambda: mgf._eval_node(MetricWhere(G, ">=", 1), pts[0], getter, {G: {"X": 3.0, "Y": 9.0}}, None))
        == "分组聚合 avg_by(g, kills) 需要在带分组轴的上下文里求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    # 传入 aggregates 与 axis_getter 时 _eval_node 正常求值
    assert mgf._eval_node(MetricWhere(plain_avg, ">=", 2), pts[0], getter, {plain_avg: 6.0}, None) is True
    assert mgf._eval_node(MetricWhere(G, ">=", 3), pts[0], getter, {G: {"X": 3.0, "Y": 9.0}}, mgf.point_axis) is True

    # 8) 入参不被修改
    assert [p.name for p in pts] == ["a", "b", "c", "d"]


# ---------------------------------------------------------------------------
# KV：走查 D LMKD 2×2 filter_grid
# ---------------------------------------------------------------------------


def test_metric_expr_on_walkthrough_d_lmkd_filter_grid():
    """走查 KV：走查 D 4 点网格 —— 表达式节点作指标位的 filter_grid（算术 / 区间 / 分组聚合 / 跨点聚合 / 报错）。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    # 1) reclaimed_file_kb - kills >= 700 → P2 / P3（599 / 600 / 800 / 800）
    expr = MetricBinary("-", "reclaimed_file_kb", "kills")
    big = res.filter_grid(MetricWhere(expr, ">=", 700))
    assert isinstance(big, WhatIfResult) and big is not res
    assert _ids(big.points) == (id(p2), id(p3))
    assert big.axis_names == res.axis_names
    assert big.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert big.values("reclaimed_file_kb") == [800, 800]
    assert big.values("kills") == [0, 0]

    # 2) 写法等价：节点 / 三元组 / 等长 list / 映射 / 单元素序列 / all
    variants = (
        MetricWhere(MetricBinary("-", "reclaimed_file_kb", "kills"), ">=", 700),
        (MetricBinary("-", "reclaimed_file_kb", "kills"), ">=", 700),
        [MetricBinary("-", "reclaimed_file_kb", "kills"), ">=", 700],
        {"metric": MetricBinary("-", "reclaimed_file_kb", "kills"), "op": ">=", "value": 700},
        [(MetricBinary("-", "reclaimed_file_kb", "kills"), ">=", 700)],
        {"all": [(MetricBinary("-", "reclaimed_file_kb", "kills"), ">=", 700)]},
    )
    for where in variants:
        other = res.filter_grid(where)
        assert other is not res and other is not big
        assert _ids(other.points) == (id(p2), id(p3))
        assert other.values("reclaimed_file_kb") == [800, 800]

    # 3) 闭区间：reclaimed - kills between [599, 600] → P0 / P1（599 = 600 - 1 命中下界）
    low = res.filter_grid(MetricBetween(MetricBinary("-", "reclaimed_file_kb", "kills"), 599, 600))
    assert _ids(low.points) == (id(p0), id(p1))
    assert low.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low.values("kills") == [1, 0]
    assert low.values("reclaimed_file_kb") == [600, 600]
    low2 = res.filter_grid(
        {"metric": MetricBinary("-", "reclaimed_file_kb", "kills"), "op": "between", "value": [599, 600]}
    )
    assert _ids(low2.points) == (id(p0), id(p1))
    low3 = res.filter_grid((MetricBinary("-", "reclaimed_file_kb", "kills"), "between", (None, 600)))
    assert _ids(low3.points) == (id(p0), id(p1))
    high = res.filter_grid(MetricBetween(MetricBinary("-", "reclaimed_file_kb", "kills"), 601, None))
    assert _ids(high.points) == (id(p2), id(p3))

    # 4) NOT：非(reclaimed - kills >= 700) → P0 / P1
    negated = res.filter_grid({"not": (MetricBinary("-", "reclaimed_file_kb", "kills"), ">=", 700)})
    assert _ids(negated.points) == (id(p0), id(p1))
    assert negated.values("reclaimed_file_kb") == [600, 600]

    # 5) 组合：all(reclaimed - kills >= 599, kills between [0, 0]) → P1 / P2 / P3
    nested = res.filter_grid(
        {
            "all": [
                (MetricBinary("-", "reclaimed_file_kb", "kills"), ">=", 599),
                ("kills", "between", (0, 0)),
            ]
        }
    )
    assert _ids(nested.points) == (id(p1), id(p2), id(p3))
    assert nested.values("kills") == [0, 0, 0]

    # 6) 指标位分组聚合：backpressure_steps - avg_by(THRASH, backpressure_steps)
    #    avg_by：THRASH=50 → (0 + 2) / 2 = 1；THRASH=300 → (0 + 2) / 2 = 1 → 逐点 0-1 / 0-1 / 2-1 / 2-1 = [-1, -1, 1, 1]
    bp_dev = MetricWhere(
        MetricBinary("-", "backpressure_steps", MetricGroupAggregate("avg_by", THRASH, "backpressure_steps")),
        ">=",
        0,
    )
    above = res.filter_grid(bp_dev)
    assert _ids(above.points) == (id(p2), id(p3))
    assert above.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert above.values("backpressure_steps") == [2, 2]

    # 7) 指标位跨点聚合：reclaimed - avg(reclaimed) = [-100, -100, 100, 100] >= 0 → P2 / P3
    above_avg = res.filter_grid(
        MetricWhere(
            MetricBinary("-", "reclaimed_file_kb", MetricAggregate("avg", "reclaimed_file_kb")), ">=", 0
        )
    )
    assert _ids(above_avg.points) == (id(p2), id(p3))
    assert above_avg.values("reclaimed_file_kb") == [800, 800]
    below_avg = res.filter_grid(
        MetricWhere(
            MetricBinary("-", "reclaimed_file_kb", MetricAggregate("avg", "reclaimed_file_kb")), "<", 0
        )
    )
    assert _ids(below_avg.points) == (id(p0), id(p1))
    assert below_avg.values("reclaimed_file_kb") == [600, 600]

    # 8) 空结果文案回显表达式描述（bp - 组均值 = [-1, -1, 1, 1]，>= 2 才无点；>= 1 会命中 P2 / P3）
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricWhere(
                    MetricBinary("-", "backpressure_steps", MetricGroupAggregate("avg_by", THRASH, "backpressure_steps")),
                    ">=",
                    2,
                )
            )
        )
        == "按指标条件 (backpressure_steps - avg_by(lmkd.thrashing_limit, backpressure_steps)) >= 2 过滤后没有任何点（当前网格共 4 个点）"
    )

    # 9) first_kill_step 为 None：表达式节点报算术文案（裸指标名 between 仍跳过 None）
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere(MetricBinary("+", "first_kill_step", 1), ">=", 1)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert _ids(res.filter_grid(MetricBetween("first_kill_step", 1, 3)).points) == (id(p0),)
    assert (
        _val_err(lambda: res.filter_grid(MetricBetween(MetricBinary("+", "first_kill_step", 1), 3, 3)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )

    # 10) 报错：字符串语法糖指标位 7.70 起接纳节点，表达式求成 float 报「不是字符串」文案（指标位折成 str 名则走旧文案）/ 未知运算符 / 未知指标
    assert (
        _val_err(lambda: res.filter_grid((MetricBinary("+", "kills", 1), "contains", "x")))
        == "指标 (kills + 1) 的取值 2.0 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: res.filter_grid({"metric": MetricBinary("+", "kills", 1), "op": "regex", "value": "^k"}))
        == "指标 (kills + 1) 的取值 2.0 不是字符串，不能用 regex"
    )
    assert (
        _val_err(lambda: res.filter_grid((MetricBinary("+", "kills", 0), "contains", "x")))
        == "指标 'kills' 的取值 1 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: res.filter_grid((MetricBinary("+", "kills", 1), "bogus", 1)))
        == "未知比较运算符 'bogus'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere(MetricBinary("+", "nope", 1), ">=", 1)))
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )

    # 11) 旧 str 条件逐字不变 + 原网格不变
    assert _ids(res.filter_grid(MetricWhere("kills", ">=", 1)).points) == (id(p0),)
    assert _ids(res.filter_grid(MetricBetween("kills", 0, 0)).points) == (id(p1), id(p2), id(p3))
    assert (
        _val_err(lambda: res.filter_grid(("kills", ">=", 99)))
        == "按指标条件 kills >= 99 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}


# ---------------------------------------------------------------------------
# KW：整机联动 CP 2×2 filter_grid
# ---------------------------------------------------------------------------


def test_metric_expr_on_global_cp_filter_grid():
    """走查 KW：整机联动 CP 2×2 —— 表达式节点作指标位的 filter_grid（算术 / 区间 / 分组聚合 / 跨点聚合 / criteria / 报错）。"""
    res = _cp_scan()
    assert isinstance(res, MemcgGlobalWhatIfResult)
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills + lmkd_blocked_steps >= 4 → [2, 4, 4, 4] → 后三点
    total = res.filter_grid(MetricWhere(MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), ">=", 4))
    assert isinstance(total, MemcgGlobalWhatIfResult) and total is not res
    assert _ids(total.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert total.axis_names == res.axis_names
    assert total.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert _cp_params(total) == [(800, 1000), (850, 0), (850, 1000)]
    assert total.values("lmkd_kills") == [2, 1, 1]
    assert total.values("lmkd_blocked_steps") == [2, 3, 3]

    # 2) 写法等价：节点 / 三元组 / 映射
    ref = MetricWhere(MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), ">=", 4)
    for where in (
        (MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), ">=", 4),
        {"metric": MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), "op": ">=", "value": 4},
        [ref],
    ):
        other = res.filter_grid(where)
        assert _ids(other.points) == (id(pts[1]), id(pts[2]), id(pts[3]))

    # 3) 指标位分组聚合：avg_by(MIN_ADJ, lmkd_blocked_steps) → 800 → (0 + 2) / 2 = 1；850 → (3 + 3) / 2 = 3
    #    逐点 lmkd_blocked_steps - 组值 = [-1, 1, 0, 0]；between [0, 0] → (850, 0) / (850, 1000)
    dev = MetricBinary(
        "-", "lmkd_blocked_steps", MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_blocked_steps")
    )
    flat = res.filter_grid(MetricBetween(dev, 0, 0))
    assert _ids(flat.points) == (id(pts[2]), id(pts[3]))
    assert flat.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert _cp_params(flat) == [(850, 0), (850, 1000)]
    assert flat.values("lmkd_blocked_steps") == [3, 3]
    assert flat.values("lmkd_kills") == [1, 1]

    # 4) 指标位跨点聚合：avg(lmkd_kills) = 1.5 → [0.5, 0.5, -0.5, -0.5] >= 0 → (800, 0) / (800, 1000)
    above = res.filter_grid(
        MetricWhere(MetricBinary("-", "lmkd_kills", MetricAggregate("avg", "lmkd_kills")), ">=", 0)
    )
    assert _ids(above.points) == (id(pts[0]), id(pts[1]))
    assert above.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1000)}
    assert _cp_params(above) == [(800, 0), (800, 1000)]
    assert above.values("lmkd_kills") == [2, 2]

    # 5) 与 criteria 叠加：先按 min_adj=850 切片再过滤（子网格 2 点，行值 3）
    with_criteria = res.filter_grid(
        (MetricBinary("-", "lmkd_blocked_steps", MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_blocked_steps")), ">=", 0),
        criteria={MIN_ADJ: 850},
    )
    assert _ids(with_criteria.points) == (id(pts[2]), id(pts[3]))
    assert _cp_params(with_criteria) == [(850, 0), (850, 1000)]
    assert with_criteria.values("lmkd_blocked_steps") == [3, 3]

    # 6) 空结果文案（整机 what-if 用「当前子网格共 N 个点」）
    assert (
        _val_err(
            lambda: res.filter_grid(MetricWhere(MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), ">=", 9))
        )
        == "按指标条件 (lmkd_kills + lmkd_blocked_steps) >= 9 过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere(MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), ">=", 9), criteria={MIN_ADJ: 850}))
        == "按指标条件 (lmkd_kills + lmkd_blocked_steps) >= 9 过滤后没有任何点（当前子网格共 2 个点）"
    )

    # 7) first_under_min_step 为 None：表达式节点报算术文案；裸指标名 between 仍跳过 None
    # 注意：x - 0 归一时会折成裸指标名 first_under_min_step（str 口径跳过 None），故用 x - 1 保持节点口径
    assert (
        _val_err(lambda: res.filter_grid(MetricBetween(MetricBinary("-", "first_under_min_step", 1), 0, 0)))
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )
    assert _ids(res.filter_grid(MetricBetween("first_under_min_step", 1, 1)).points) == (
        id(pts[1]),
        id(pts[2]),
        id(pts[3]),
    )

    # 8) 报错：字符串语法糖指标位 7.70 起接纳节点（表达式求成 float 报非字符串文案）/ 未知指标
    assert (
        _val_err(lambda: res.filter_grid((MetricBinary("+", "lmkd_kills", 1), "startswith", "x")))
        == "指标 (lmkd_kills + 1) 的取值 3.0 不是字符串，不能用 startswith"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricWhere(MetricBinary("+", "nope", 1), ">=", 1)))
        == "未知指标 'nope'（可用扁平化 summary 字段、first_under_min_step）"
    )

    # 9) 旧 str 条件逐字不变 + 原网格不变
    assert _ids(res.filter_grid(MetricWhere("lmkd_kills", ">=", 2)).points) == (id(pts[0]), id(pts[1]))
    assert _ids(res.filter_grid(MetricBetween("lmkd_blocked_steps", 3, 3)).points) == (id(pts[2]), id(pts[3]))
    assert (
        _val_err(lambda: res.filter_grid(("lmkd_kills", ">=", 9)))
        == "按指标条件 lmkd_kills >= 9 过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert len(res) == 4
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
