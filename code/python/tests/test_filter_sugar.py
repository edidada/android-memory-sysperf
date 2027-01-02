"""过滤表达式的语法糖（区间 `between` / 文本 `contains·startswith·endswith` / 正则 `regex`）自测（7.45；knowledge/04 第 4.30 节）。

7.41 ~ 7.44 把派生指标筛选做成「6 个比较运算符 + `all / any / not` 布尔组合 + Top-N」，但字符串类条件（如
`reason contains 'kill'`）和区间类条件（如 `kills between [1, 3]`）仍要拆成多条比较或自己写闭包。7.45 在
`memcg_global_filter` 新增 `FILTER_SUGAR_OPS = ("between", "contains", "startswith", "endswith", "regex")` 与五个
frozen 节点 `MetricBetween / MetricContains / MetricStartswith / MetricEndswith / MetricRegex`、求值函数
`sugar_matches`，三个写法（节点 / 三元组 `(metric, op, value)` / 映射 `{"metric","op","value"}`）统一经
`normalize_filter` 归一，六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得语法糖；`FILTER_OPS`
6 个比较运算符、`MetricWhere` 校验与 `normalize_where` 平铺契约保持原样。

走查 GD ~ GI：
- GD 纯层：五个节点的构造 / 字段 / eq / hash / 全部校验报错文案；`sugar_matches` 语义（闭区间、单边开界、`None`
  一律 `False`、`NaN` → `False`、`bool` / 非数值 / 非字符串报错、文本区分大小写、正则 `re.search` 与 `(?i)`）；
  `normalize_filter` 对五种写法的归一 / 幂等 / 嵌套展平 / 三元组 of 语法糖节点；`describe_filter` 格式
  （`m between [lo, hi]` / `m contains 'x'` / `m startswith 'x'` / `m endswith 'x'` / `m regex 'x'`、在 `all` / `any`
  里按叶子不加括号）；`normalize_where` / `check_filter_where` 仍拒绝语法糖（未知比较运算符旧文案）；
  `filter_by_metrics` 对合成点的过滤、`None` 不匹配不报错、短路（首个 OR 分支已定局时不再取未知指标）、
  报错透传、六个模块导出同一组节点类；
- GE 走查 D 2×2 `lmkd_whatif.WhatIfResult.filter_grid`：`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800,
  800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`——`between` 单点区间 / 双边界 /
  单边开界 / `None` 取值不匹配（`first_kill_step`）、四种写法等价、嵌 `all` / `any` / `not`、空结果文案带语法糖
  描述、`contains / startswith / endswith / regex` 对数值指标报错、未知指标 / 非法正则 / 空条件；
- GF 走查 O 6 点与走查 P 6 点 `memcg_whatif.MemcgWhatIfResult.filter_grid`：`group.bg.throttled_steps [0, 0, 3, 1,
  2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]` 与
  `oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375,
  3 450, 3 475, 3 250, 3 375]`；
- GG 走查 G 4 行 `cost_benefit.CostBenefitReport.filter_grid`：`peak_some [23.0, 26.0, 30.0, 33.0]`、
  `backpressure_steps [2, 2, 1, 1]`、`compress_ms` 全 6.0、轴快照字段 `some_threshold` 可作指标、非数值字段 /
  未知指标 / 文本运算符对数值指标报错；
- GH 走查 Q 12 行 `memcg_cost_benefit.MemcgCostBenefitReport.filter_grid`：`compress_ms` 行 7 = 4.5 / 行 11 =
  3.0、`free_floor_kb` 行 6/7 = 3 350、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`
  的单点 / 单边 / 组合 / `high_kb` 等轴元组收窄 / 报错 / 原报告不变；
- GI 整机联动两层：what-if CP 2×2（`min_adj [800, 850] × kill_timeout_ms [0, 1 000]`，`lmkd_kills [2, 2, 1, 1]`、
  `lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`——`None` 在 `between` 下不匹配、在 `not`
  下匹配、可与 `criteria` 叠加）与代价-收益报告 DI 3 行（`low (500,) × protect (True,) × lmkd_kill_timeout_ms
  (0, 1 000, 2 000)`，`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`）
  —— 过滤、轴收窄、子报告上再过滤（链式）、报错（含 `first_under_min_step` 不在行摘要）、原对象不变。
"""
from types import SimpleNamespace

import pytest

import sysperf.cost_benefit as cost_benefit_mod
import sysperf.lmkd_whatif as lmkd_whatif_mod
import sysperf.memcg_cost_benefit as memcg_cost_benefit_mod
import sysperf.memcg_global_cost_benefit as memcg_global_cost_benefit_mod
import sysperf.memcg_global_filter as mgf
import sysperf.memcg_global_whatif as memcg_global_whatif_mod
import sysperf.memcg_whatif as memcg_whatif_mod
from sysperf.cost_benefit import CostBenefitReport, run_cost_benefit_scan
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfResult, run_grid
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from sysperf.memcg_cost_benefit import MemcgCostBenefitReport, run_memcg_cost_benefit_scan
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig
from sysperf.memcg_global_cost_benefit import (
    MemcgGlobalCostBenefitReport,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_filter import (
    FILTER_GRID_NO_CONDITIONS,
    FILTER_OPS,
    FILTER_SUGAR_OPS,
    MetricAll,
    MetricAny,
    MetricBetween,
    MetricContains,
    MetricEndswith,
    MetricNot,
    MetricRegex,
    MetricStartswith,
    MetricWhere,
    check_filter_expr,
    check_filter_where,
    describe_filter,
    filter_by_metrics,
    normalize_filter,
    normalize_where,
    sugar_matches,
)
from sysperf.memcg_global_whatif import (
    MemcgGlobalWhatIfResult,
    run_memcg_global_grid,
)
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
SWAP_COST_CB = "swap_cost.swap_cost_some_per_mb"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
APP_MAX = "group.app.max_kb"
CR = "memcg.compress_ratio"
MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
LOW = "link.low_kb"
PROTECT = "link.protect_low"

SUGAR_CLASSES = (
    MetricBetween,
    MetricContains,
    MetricStartswith,
    MetricEndswith,
    MetricRegex,
)


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(points) -> tuple:
    return tuple(id(p) for p in points)


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_top_n_rank / test_filter_logic_expr 同口径）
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
    """走查 D 2×2 网格 4 点：`(40.0, 50.0)` 杀 / `(40.0, 300.0)` 不杀 / `(6.0, 50.0)`、`(6.0, 300.0)` 反压不杀。"""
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


def _n_groups():
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=1_300)]


def _n_members():
    return [
        MemcgMember("app_ui", 301, "app", 300, anon_kb=400, state=ACTIVE),
        MemcgMember("app_cache", 302, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("app_service", 303, "app", 600, anon_kb=100, file_kb=100, state=CACHED),
    ]


N_STEPS = [
    (0, [MemcgCharge(303, file_kb=300)]),
    (1_000, [MemcgCharge(301, anon_kb=500)]),
    (2_000, [MemcgCharge(301, anon_kb=500)]),
    (3_000, [MemcgCharge(301, anon_kb=100)]),
    (4_000, []),
]


def _n_config():
    return MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)


def _walk_o_grid() -> MemcgWhatIfResult:
    """走查 O 6 点：`group.bg.high_kb [0, 1 000, 1 600] × memcg.zram_limit_kb [0, 1 000]`。"""
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _walk_p_grid() -> MemcgWhatIfResult:
    """走查 P 6 点：`group.app.max_kb [0, 1 300, 1 600] × memcg.compress_ratio [2.0, 4.0]`。"""
    return run_memcg_grid(
        _n_groups(),
        _n_members,
        N_STEPS,
        {"group.app.max_kb": [0, 1_300, 1_600], "memcg.compress_ratio": [2.0, 4.0]},
        config=_n_config(),
        free_kb=4_000,
    )


def _cb_scan_cfg() -> SimConfig:
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=6.0, full_threshold=100.0, target_margin_kb=200
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=0.0,
            compress_ms_per_mb=5.12,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
    )


def _cb_proc() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


CB_STEPS = [(0, 350), (1_000, 350)]


def _walk_g_report() -> CostBenefitReport:
    """走查 G 2×2 报告 4 行：A (6.0, 0.0) / B (6.0, 2.56) / C (20.0, 0.0) / D (20.0, 2.56)。"""
    return run_cost_benefit_scan(
        _cb_scan_cfg(),
        lambda: [_cb_proc()],
        CB_STEPS,
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def _walk_q_report() -> MemcgCostBenefitReport:
    """走查 Q 12 行：`high [0, 1 000, 1 600] × zram [0, 1 000] × compress_ms_per_mb [0.0, 5.12]`。"""
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members,
        M_STEPS,
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


# ---- 整机联动两层（7.29 走查 CI 底座，与 test_top_n_rank / test_memcg_global_metric_filter 同口径） ----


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


def _cp_params(res):
    return [(p.params[MIN_ADJ], p.params[TIMEOUT]) for p in res.points]


# ---------------------------------------------------------------------------
# GD：纯层（五个语法糖节点 / sugar_matches / normalize_filter / describe_filter / filter_by_metrics）
# ---------------------------------------------------------------------------


def _synth_points():
    rows = [
        ("a", {"kills": 0, "reason": "kill_timeout", "free": 2_700, "flag": True, "nil": None}),
        ("b", {"kills": 1, "reason": "no_victim", "free": 3_350, "flag": False, "nil": None}),
        ("c", {"kills": 2, "reason": "kill_timeout", "free": 3_200, "flag": True, "nil": 5}),
        ("d", {"kills": 3, "reason": "lmkd_blocked", "free": 2_700, "flag": False, "nil": 1}),
        ("e", {"kills": 4, "reason": "kill_no_victim", "free": 2_900, "flag": True, "nil": None}),
    ]
    return [SimpleNamespace(name=n, params={"n": n}, summary=s) for n, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def test_filter_sugar_pure_layer():
    """走查 GD：语法糖节点构造 / 求值 / 归一 / 描述 / 过滤的纯层行为。"""
    # 1) 常量与导出
    assert FILTER_SUGAR_OPS == ("between", "contains", "startswith", "endswith", "regex")
    assert FILTER_OPS == ("==", "!=", "<", "<=", ">", ">=")
    assert "between" not in FILTER_OPS
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        for cls in SUGAR_CLASSES:
            assert getattr(mod, cls.__name__) is cls
        assert mod.MetricWhere is MetricWhere

    # 2) 节点构造与字段
    rng = MetricBetween("kills", 1, 3)
    assert (rng.metric, rng.low, rng.high) == ("kills", 1, 3)
    assert MetricBetween("kills", None, 3).low is None
    assert MetricBetween("kills", 2, None).high is None
    assert MetricBetween("kills", 3, 3).low == MetricBetween("kills", 3, 3).high
    assert MetricBetween("kills", 1, 3) == MetricBetween("kills", 1, 3)
    assert MetricContains("reason", "kill").text == "kill"
    assert MetricStartswith("reason", "kill").text == "kill"
    assert MetricEndswith("reason", "timeout").text == "timeout"
    assert MetricRegex("reason", "^kill").pattern == "^kill"
    assert MetricRegex("reason", "^a") == MetricRegex("reason", "^a")
    assert len({MetricRegex("reason", "^a"), MetricRegex("reason", "^a")}) == 1
    assert hash(MetricBetween("kills", 1, 3)) == hash(MetricBetween("kills", 1, 3))

    # 3) 构造校验与报错文案
    assert _val_err(lambda: MetricBetween("", 1, 3)) == "指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricBetween(5, 1, 3)) == "指标名必须是非空字符串，得到 5"
    assert _val_err(lambda: MetricContains("", "x")) == "指标名必须是非空字符串，得到 ''"
    assert (
        _val_err(lambda: MetricRegex(7, "^a")) == "指标名必须是非空字符串，得到 7"
    )
    assert (
        _val_err(lambda: MetricBetween("kills", "a", 3))
        == "指标条件 'kills' 的区间阈值必须是数值或 None，得到 'a'"
    )
    assert (
        _val_err(lambda: MetricBetween("kills", 1, True))
        == "指标条件 'kills' 的区间阈值必须是数值或 None，得到 True"
    )
    assert (
        _val_err(lambda: MetricBetween("kills", False, 3))
        == "指标条件 'kills' 的区间阈值必须是数值或 None，得到 False"
    )
    assert (
        _val_err(lambda: MetricBetween("kills", float("nan"), 3))
        == "指标条件 'kills' 的区间阈值不能是 NaN"
    )
    assert (
        _val_err(lambda: MetricBetween("kills", 1, float("nan")))
        == "指标条件 'kills' 的区间阈值不能是 NaN"
    )
    assert (
        _val_err(lambda: MetricBetween("kills", None, None))
        == "区间条件至少需要下界或上界之一（指标 'kills' 得到 (None, None)）"
    )
    assert (
        _val_err(lambda: MetricBetween("kills", 5, 3))
        == "区间条件 'kills' 的下界 5 不能大于上界 3"
    )
    assert (
        _val_err(lambda: MetricContains("reason", 5))
        == "语法糖条件 'contains' 的文本必须是非空字符串，得到 5"
    )
    assert (
        _val_err(lambda: MetricContains("reason", ""))
        == "语法糖条件 'contains' 的文本必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: MetricStartswith("reason", None))
        == "语法糖条件 'startswith' 的文本必须是非空字符串，得到 None"
    )
    assert (
        _val_err(lambda: MetricEndswith("reason", ""))
        == "语法糖条件 'endswith' 的文本必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: MetricRegex("reason", 5))
        == "语法糖条件 'regex' 的模式必须是非空字符串，得到 5"
    )
    assert (
        _val_err(lambda: MetricRegex("reason", ""))
        == "语法糖条件 'regex' 的模式必须是非空字符串，得到 ''"
    )
    assert _val_err(lambda: MetricRegex("reason", "[")).startswith(
        "语法糖条件 'regex' 的模式 '[' 无法编译: "
    )

    # 4) sugar_matches：闭区间 / 单边开界 / None / NaN / 报错
    for actual, expected in ((0, False), (1, True), (2.5, True), (3, True), (4, False)):
        assert sugar_matches(actual, rng) is expected
    assert sugar_matches(None, rng) is False
    assert sugar_matches(float("nan"), rng) is False
    upto = MetricBetween("kills", None, 3)
    assert sugar_matches(-5, upto) is True and sugar_matches(3, upto) is True
    assert sugar_matches(3.5, upto) is False
    from_two = MetricBetween("kills", 2, None)
    assert sugar_matches(1.9, from_two) is False and sugar_matches(2, from_two) is True
    assert sugar_matches(99, from_two) is True
    assert (
        _val_err(lambda: sugar_matches(True, rng))
        == "指标 'kills' 的取值 True 是 bool，不能用于 between 区间比较"
    )
    assert (
        _val_err(lambda: sugar_matches("2", rng))
        == "指标 'kills' 的取值 '2' 不是数值，不能用 between"
    )
    assert (
        _val_err(lambda: sugar_matches([1], rng))
        == "指标 'kills' 的取值 [1] 不是数值，不能用 between"
    )
    contains = MetricContains("reason", "kill")
    assert sugar_matches("lmkd_kill", contains) is True
    assert sugar_matches("lmkd_blocked", contains) is False
    assert sugar_matches("KILL", contains) is False
    assert sugar_matches(None, contains) is False
    starts = MetricStartswith("reason", "kill")
    assert sugar_matches("kill_timeout", starts) is True
    assert sugar_matches("timeout_kill", starts) is False
    ends = MetricEndswith("reason", "timeout")
    assert sugar_matches("kill_timeout", ends) is True
    assert sugar_matches("kill_timeout_ms", ends) is False
    assert sugar_matches(None, ends) is False
    assert (
        _val_err(lambda: sugar_matches(5, contains))
        == "指标 'reason' 的取值 5 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: sugar_matches(True, starts))
        == "指标 'reason' 的取值 True 不是字符串，不能用 startswith"
    )
    assert (
        _val_err(lambda: sugar_matches(6, ends))
        == "指标 'reason' 的取值 6 不是字符串，不能用 endswith"
    )
    regex_head = MetricRegex("reason", "^kill")
    assert sugar_matches("kill_timeout", regex_head) is True
    assert sugar_matches("lmkd_kill", regex_head) is False
    assert sugar_matches(None, regex_head) is False
    assert sugar_matches("kill_timeout", MetricRegex("reason", "timeout$")) is True
    assert sugar_matches("kill_timeout_ms", MetricRegex("reason", "timeout$")) is False
    assert sugar_matches("x_KILL_y", MetricRegex("reason", "(?i)kill")) is True
    assert (
        sugar_matches("kill_no_victim", MetricRegex("reason", r"kill.*(timeout|victim)"))
        is True
    )
    assert (
        _val_err(lambda: sugar_matches(7, regex_head))
        == "指标 'reason' 的取值 7 不是字符串，不能用 regex"
    )
    assert _val_err(lambda: sugar_matches(1, "x")) == "不支持的语法糖节点 'x'"
    assert (
        _val_err(lambda: sugar_matches(1, MetricWhere("k", "==", 1)))
        == "不支持的语法糖节点 MetricWhere(metric='k', op='==', value=1)"
    )

    # 5) normalize_filter：五种写法 / 幂等 / 节点原样
    assert normalize_filter(("kills", "between", (1, 3))) == rng
    assert normalize_filter(["kills", "between", [1, 3]]) == rng
    assert normalize_filter({"metric": "kills", "op": "between", "value": (1, 3)}) == rng
    assert normalize_filter({"metric": "kills", "op": "between", "value": [1, 3]}) == rng
    assert normalize_filter(rng) is rng
    assert normalize_filter(("reason", "contains", "kill")) == contains
    assert normalize_filter({"metric": "reason", "op": "contains", "value": "kill"}) == contains
    assert normalize_filter(("reason", "startswith", "kill")) == starts
    assert normalize_filter({"metric": "reason", "op": "startswith", "value": "kill"}) == starts
    assert normalize_filter(("reason", "endswith", "timeout")) == ends
    assert normalize_filter({"metric": "reason", "op": "endswith", "value": "timeout"}) == ends
    assert normalize_filter(("reason", "regex", "^kill")) == regex_head
    assert normalize_filter({"metric": "reason", "op": "regex", "value": "^kill"}) == regex_head
    assert normalize_filter(normalize_filter(("kills", "between", [1, 3]))) == rng
    assert normalize_filter(None) is None
    assert normalize_filter([]) is None
    assert normalize_filter(()) is None

    # 6) 序列 / 布尔组合 / 嵌套展平 / 双重取反
    seq = normalize_filter(
        [("kills", "between", (0, 0)), {"metric": "reclaimed_file_kb", "op": ">=", "value": 800}]
    )
    assert seq == MetricAll((MetricBetween("kills", 0, 0), MetricWhere("reclaimed_file_kb", ">=", 800)))
    assert normalize_filter([("kills", "between", (0, 0))]) == MetricBetween("kills", 0, 0)
    three = normalize_filter(
        (
            MetricContains("r", "a"),
            MetricStartswith("r", "b"),
            MetricEndswith("r", "c"),
        )
    )
    assert three == MetricAll(
        (MetricContains("r", "a"), MetricStartswith("r", "b"), MetricEndswith("r", "c"))
    )
    mixed = normalize_filter(
        {"all": [("kills", "between", (0, 0)), {"not": ("reason", "contains", "kill")}]}
    )
    assert mixed == MetricAll((MetricBetween("kills", 0, 0), MetricNot(contains)))
    nested = normalize_filter(
        {"all": [{"all": [("kills", "between", (0, 0))]}, ("reason", "regex", "^a")]}
    )
    assert nested == MetricAll((MetricBetween("kills", 0, 0), MetricRegex("reason", "^a")))
    assert normalize_filter(
        {"any": [("kills", "between", (0, 0)), {"not": {"not": ("reason", "regex", "^a")}}]}
    ) == MetricAny((MetricBetween("kills", 0, 0), MetricRegex("reason", "^a")))
    assert normalize_filter(MetricNot(MetricNot(("kills", "between", (1, 3))))) == rng
    assert MetricNot(("kills", "between", (1, 3))).child == rng

    # 7) 旧契约不变：normalize_where / check_filter_where 仍不认语法糖；未知运算符旧文案
    assert normalize_where(("kills", ">=", 1)) == (MetricWhere("kills", ">=", 1),)
    unknown_between = "未知比较运算符 'between'（可选: '==', '!=', '<', '<=', '>', '>='）"
    unknown_contains = "未知比较运算符 'contains'（可选: '==', '!=', '<', '<=', '>', '>='）"
    assert _val_err(lambda: normalize_where(("kills", "between", (1, 3)))) == unknown_between
    assert (
        _val_err(lambda: normalize_where({"metric": "reason", "op": "contains", "value": "kill"}))
        == unknown_contains
    )
    assert _val_err(lambda: check_filter_where(("kills", "between", (1, 3)))) == unknown_between
    assert (
        _val_err(lambda: normalize_filter(("kills", "in", (1, 2))))
        == "未知比较运算符 'in'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert (
        _val_err(lambda: normalize_filter(("kills", "between", 5)))
        == "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 5"
    )
    assert (
        _val_err(lambda: normalize_filter(("kills", "between", "ab")))
        == "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 'ab'"
    )
    assert (
        _val_err(lambda: normalize_filter(("kills", "between", (1,))))
        == "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 (1,)"
    )
    assert (
        _val_err(lambda: normalize_filter({"metric": "kills", "op": "between", "value": [1, 2, 3]}))
        == "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 [1, 2, 3]"
    )
    assert (
        _val_err(lambda: normalize_filter({"metric": "kills", "op": "between", "value": 9}))
        == "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 9"
    )
    assert check_filter_expr(("kills", "between", (0, 1))) == MetricBetween("kills", 0, 1)
    assert _val_err(lambda: check_filter_expr([])) == FILTER_GRID_NO_CONDITIONS

    # 8) describe_filter 格式
    assert describe_filter(None) == "（空）"
    assert describe_filter(("kills", "between", (0, 0))) == "kills between [0, 0]"
    assert describe_filter(MetricBetween("kills", None, 3)) == "kills between [None, 3]"
    assert describe_filter(MetricBetween("kills", 2, None)) == "kills between [2, None]"
    assert describe_filter(("reason", "contains", "kill")) == "reason contains 'kill'"
    assert describe_filter(("reason", "startswith", "kill")) == "reason startswith 'kill'"
    assert describe_filter(("reason", "endswith", "timeout")) == "reason endswith 'timeout'"
    assert describe_filter(("reason", "regex", "^kill")) == "reason regex '^kill'"
    assert describe_filter(mixed) == "kills between [0, 0] 且 (非(reason contains 'kill'))"
    assert describe_filter(nested) == "kills between [0, 0] 且 reason regex '^a'"
    assert (
        describe_filter({"any": [("kills", "between", (0, 0)), ("kills", ">=", 4)]})
        == "kills between [0, 0] 或 kills >= 4"
    )
    assert (
        describe_filter(MetricNot(("reason", "startswith", "kill")))
        == "非(reason startswith 'kill')"
    )
    # 平铺条件与 describe_where 仍逐字符一致
    flat = [MetricWhere("kills", ">=", 1), MetricWhere("reclaimed_file_kb", "<=", 800)]
    assert describe_filter(flat) == "kills >= 1 且 reclaimed_file_kb <= 800"
    assert describe_filter(flat) == mgf.describe_where(tuple(flat))

    # 9) filter_by_metrics 纯层：区间 / 文本 / 正则 / None / 组合 / 短路 / 报错透传
    points = _synth_points()
    names = lambda kept: [p.name for p in kept]  # noqa: E731

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    assert names(keep(("kills", "between", (1, 3)))) == ["b", "c", "d"]
    assert names(keep(MetricBetween("kills", None, 2))) == ["a", "b", "c"]
    assert names(keep(MetricBetween("kills", 3, None))) == ["d", "e"]
    assert keep(("kills", "between", (1, 3))) == tuple(
        p for p in points if p.name in ("b", "c", "d")
    )
    assert names(keep(("reason", "contains", "kill"))) == ["a", "c", "e"]
    assert names(keep(("reason", "contains", "no_victim"))) == ["b", "e"]
    assert names(keep(("reason", "startswith", "kill"))) == ["a", "c", "e"]
    assert names(keep(("reason", "endswith", "timeout"))) == ["a", "c"]
    assert names(keep(("reason", "endswith", "victim"))) == ["b", "e"]
    assert names(keep(("reason", "regex", "^kill.*timeout$"))) == ["a", "c"]
    assert names(keep(("reason", "regex", "victim$"))) == ["b", "e"]
    assert names(keep(("reason", "regex", "(?i)NO_VICTIM"))) == ["b", "e"]
    # nil：a / b / e 为 None（区间不匹配、不报错）；c = 5 / d = 1 非数值（文本 / 正则到 c 即报错）
    assert names(keep(("nil", "between", (1, 5)))) == ["c", "d"]
    assert names(keep(("nil", "between", (5, 9)))) == ["c"]
    assert (
        _val_err(lambda: keep(("nil", "contains", "5")))
        == "指标 'nil' 的取值 5 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: keep(("nil", "startswith", "5")))
        == "指标 'nil' 的取值 5 不是字符串，不能用 startswith"
    )
    assert (
        _val_err(lambda: keep(("nil", "endswith", "5")))
        == "指标 'nil' 的取值 5 不是字符串，不能用 endswith"
    )
    assert (
        _val_err(lambda: keep(("nil", "regex", "5")))
        == "指标 'nil' 的取值 5 不是字符串，不能用 regex"
    )
    # 布尔组合：AND / OR / NOT 嵌语法糖
    assert names(
        keep({"all": [("reason", "contains", "kill"), {"not": ("kills", "between", (2, 4))}]})
    ) == ["a"]
    assert names(
        keep({"any": [("reason", "regex", "victim$"), ("kills", "between", (0, 0))]})
    ) == ["a", "b", "e"]
    assert names(keep({"not": ("reason", "startswith", "kill")})) == ["b", "d"]
    # 短路：OR 首个语法糖分支为真时不再求值后面的未知指标
    short = [points[0]]
    kept_one = filter_by_metrics(
        short,
        {"any": [("kills", "between", (0, 0)), ("no_such_field", "contains", "x")]},
        metric_getter=_synth_getter,
    )
    assert names(kept_one) == ["a"]
    assert (
        _val_err(
            lambda: keep({"any": [("kills", "between", (0, 0)), ("no_such_field", "contains", "x")]})
        )
        == "未知指标 'no_such_field'"
    )
    # 报错透传：类型不匹配 / 未知指标
    assert (
        _val_err(lambda: keep(("kills", "contains", "1")))
        == "指标 'kills' 的取值 0 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: keep(("reason", "between", (1, 2))))
        == "指标 'reason' 的取值 'kill_timeout' 不是数值，不能用 between"
    )
    assert (
        _val_err(lambda: keep(("flag", "between", (0, 1))))
        == "指标 'flag' 的取值 True 是 bool，不能用于 between 区间比较"
    )
    assert (
        _val_err(lambda: keep(("kills", "regex", "x")))
        == "指标 'kills' 的取值 0 不是字符串，不能用 regex"
    )
    assert _val_err(lambda: keep(("bogus", "between", (0, 1)))) == "未知指标 'bogus'"
    # 空 where 全部保留且不求值
    assert filter_by_metrics(points, None, metric_getter=_synth_getter) == tuple(points)
    assert filter_by_metrics(points, [], metric_getter=_synth_getter) == tuple(points)


# ---------------------------------------------------------------------------
# GE：走查 D 2×2 lmkd_whatif
# ---------------------------------------------------------------------------


def test_sugar_filter_on_walkthrough_d_lmkd():
    """走查 GE：走查 D 4 点网格 —— 区间 / None / 布尔组合 / 四种写法等价 / 报错 / 原网格不变。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    # 1) kills between [0, 0]：P1 / P2 / P3；两轴都保留原取值
    no_kill = res.filter_grid(("kills", "between", (0, 0)))
    assert isinstance(no_kill, WhatIfResult) and no_kill is not res
    assert _ids(no_kill.points) == (id(p1), id(p2), id(p3))
    assert no_kill.axis_names == res.axis_names
    assert no_kill.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert no_kill.values("kills") == [0, 0, 0]
    assert no_kill.values("reclaimed_file_kb") == [600, 800, 800]
    assert no_kill.values("backpressure_steps") == [0, 2, 2]
    assert no_kill.values("first_kill_step") == [None, None, None]

    # 2) 四种写法等价：节点 / 映射（list 值）/ 单元素序列 / 嵌套 all
    variants = (
        MetricBetween("kills", 0, 0),
        {"metric": "kills", "op": "between", "value": [0, 0]},
        [("kills", "between", [0, 0])],
        {"all": [{"metric": "kills", "op": "between", "value": (0, 0)}]},
    )
    for where in variants:
        other = res.filter_grid(where)
        assert other is not res and other is not no_kill
        assert _ids(other.points) == (id(p1), id(p2), id(p3))
        assert other.values("kills") == [0, 0, 0]
        assert other.values("first_kill_step") == [None, None, None]

    # 3) NOT：非(kills between [0, 0]) → 只剩 P0
    only_kill = res.filter_grid({"not": ("kills", "between", (0, 0))})
    assert _ids(only_kill.points) == (id(p0),)
    assert only_kill.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert only_kill.values("kills") == [1]
    assert only_kill.values("reclaimed_file_kb") == [600]
    assert only_kill.values("first_kill_step") == [2]

    # 4) 闭区间命中上界（601 ≤ reclaimed ≤ 800 → P2 / P3）
    big = res.filter_grid(("reclaimed_file_kb", "between", (601, 800)))
    assert _ids(big.points) == (id(p2), id(p3))
    assert big.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert big.values("reclaimed_file_kb") == [800, 800]
    assert big.values("backpressure_steps") == [2, 2]

    # 5) 单边开界：≤ 600 → P0 / P1；≥ 800 → P2 / P3
    low = res.filter_grid(MetricBetween("reclaimed_file_kb", None, 600))
    assert _ids(low.points) == (id(p0), id(p1))
    assert low.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low.values("reclaimed_file_kb") == [600, 600]
    assert low.values("backpressure_steps") == [0, 0]
    high = res.filter_grid({"metric": "reclaimed_file_kb", "op": "between", "value": (800, None)})
    assert _ids(high.points) == (id(p2), id(p3))
    assert high.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert high.values("reclaimed_file_kb") == [800, 800]

    # 6) 组合：all(kills between [0, 0], not(reclaimed between [800, 800])) → P1
    nested = res.filter_grid(
        {
            "all": [
                ("kills", "between", (0, 0)),
                {"not": {"metric": "reclaimed_file_kb", "op": "between", "value": (800, 800)}},
            ]
        }
    )
    assert _ids(nested.points) == (id(p1),)
    assert nested.axis_values == {SOME: (40.0,), THRASH: (300.0,)}
    assert nested.values("kills") == [0]
    assert nested.values("reclaimed_file_kb") == [600]
    assert nested.values("backpressure_steps") == [0]

    # 7) OR：any(kills between [1, 1], backpressure between [2, 2]) → P0 / P2 / P3
    either = res.filter_grid(
        {"any": [("kills", "between", (1, 1)), ("backpressure_steps", "between", [2, 2])]}
    )
    assert _ids(either.points) == (id(p0), id(p2), id(p3))
    assert either.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert either.values("kills") == [1, 0, 0]
    assert either.values("backpressure_steps") == [0, 2, 2]

    # 8) None 派生指标在 between 下不匹配（不报错）：first_kill_step between [1, 9] → P0；between [None, 2] → P0
    killed = res.filter_grid(("first_kill_step", "between", (1, 9)))
    assert _ids(killed.points) == (id(p0),)
    assert killed.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert killed.values("first_kill_step") == [2]
    killed2 = res.filter_grid(MetricBetween("first_kill_step", None, 2))
    assert _ids(killed2.points) == (id(p0),)
    assert killed2.values("first_kill_step") == [2]

    # 9) 空结果文案带语法糖描述
    assert (
        _val_err(lambda: res.filter_grid(("kills", "between", (5, 9))))
        == "按指标条件 kills between [5, 9] 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                {
                    "all": [
                        ("kills", "between", (1, 1)),
                        {"not": ("reclaimed_file_kb", "between", (600, 600))},
                    ]
                }
            )
        )
        == "按指标条件 kills between [1, 1] 且 (非(reclaimed_file_kb between [600, 600])) 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(lambda: res.filter_grid({"not": ("kills", "between", (0, 4))}))
        == "按指标条件 非(kills between [0, 4]) 过滤后没有任何点（当前网格共 4 个点）"
    )

    # 10) 报错：文本 / 正则运算符对数值指标；未知指标；非法正则；空条件；非法区间
    for op in ("contains", "startswith", "endswith", "regex"):
        assert (
            _val_err(lambda op=op: res.filter_grid(("kills", op, "1")))
            == f"指标 'kills' 的取值 1 不是字符串，不能用 {op}"
        )
    assert (
        _val_err(lambda: res.filter_grid(("bogus", "between", (0, 1))))
        == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid(("kills", "regex", "["))).startswith(
        "语法糖条件 'regex' 的模式 '[' 无法编译: "
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert (
        _val_err(lambda: res.filter_grid(MetricBetween("reclaimed_file_kb", None, None)))
        == "区间条件至少需要下界或上界之一（指标 'reclaimed_file_kb' 得到 (None, None)）"
    )
    assert (
        _val_err(lambda: res.filter_grid(("reclaimed_file_kb", "between", (800, 600))))
        == "区间条件 'reclaimed_file_kb' 的下界 800 不能大于上界 600"
    )

    # 11) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("first_kill_step") == [2, None, None, None]


# ---------------------------------------------------------------------------
# GF：走查 O / P memcg_whatif
# ---------------------------------------------------------------------------


def test_sugar_filter_on_walkthrough_o_and_p_memcg():
    """走查 GF：走查 O 6 点（bg.high × zram）与走查 P 6 点（app.max × compress_ratio）的语法糖过滤。"""
    # ---- 走查 O ----
    res = _walk_o_grid()
    assert len(res) == 6
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = res.points

    # 1) free_kb 单点区间 [2700, 2700] → O0 / O1；high 轴收窄到 (0,)
    low_free = res.filter_grid(("free_kb", "between", (2_700, 2_700)))
    assert isinstance(low_free, MemcgWhatIfResult) and low_free is not res
    assert _ids(low_free.points) == (id(o0), id(o1))
    assert low_free.axis_names == res.axis_names
    assert low_free.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
    assert low_free.values("free_kb") == [2_700, 2_700]
    assert low_free.values("group.bg.throttled_steps") == [0, 0]
    assert low_free.values("group.bg.swapped_kb") == [0, 0]

    # 2) throttled_steps between [2, 3]（映射 + list 值）→ O2 (3) / O4 (2)；zram 轴收窄到 (0,)
    throttled = res.filter_grid(
        {"metric": "group.bg.throttled_steps", "op": "between", "value": [2, 3]}
    )
    assert _ids(throttled.points) == (id(o2), id(o4))
    assert throttled.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert throttled.values("group.bg.throttled_steps") == [3, 2]
    assert throttled.values("free_kb") == [2_900, 2_900]

    # 3) swapped_kb between [600, 900] → O3 (900) / O5 (600)；zram 轴收窄到 (1000,)
    swapped = res.filter_grid(("group.bg.swapped_kb", "between", (600, 900)))
    assert _ids(swapped.points) == (id(o3), id(o5))
    assert swapped.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert swapped.values("group.bg.swapped_kb") == [900, 600]
    assert swapped.values("free_kb") == [3_350, 3_200]

    # 4) 单边开界：free_kb >= 3250 → O3；free_kb <= 2700 → O0 / O1
    high_free = res.filter_grid(("free_kb", "between", (3_250, None)))
    assert _ids(high_free.points) == (id(o3),)
    assert high_free.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    assert high_free.values("free_kb") == [3_350]
    assert high_free.values("group.bg.throttled_steps") == [1]
    assert high_free.values("group.bg.swapped_kb") == [900]
    no_high = res.filter_grid(MetricBetween("free_kb", None, 2_700))
    assert _ids(no_high.points) == (id(o0), id(o1))
    assert no_high.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
    assert no_high.values("free_kb") == [2_700, 2_700]

    # 5) OR：throttled between [3, 3] 或 swapped between [600, 600] → O2 / O5
    either = res.filter_grid(
        {
            "any": [
                ("group.bg.throttled_steps", "between", (3, 3)),
                ("group.bg.swapped_kb", "between", (600, 600)),
            ]
        }
    )
    assert _ids(either.points) == (id(o2), id(o5))
    assert either.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert either.values("group.bg.throttled_steps") == [3, 0]
    assert either.values("group.bg.swapped_kb") == [0, 600]
    assert either.values("free_kb") == [2_900, 3_200]

    # 6) NOT：非(throttled between [1, 2]) → O0 / O1 / O2 / O5（O3 = 1、O4 = 2 被排除）
    not_mid = res.filter_grid({"not": ("group.bg.throttled_steps", "between", (1, 2))})
    assert _ids(not_mid.points) == (id(o0), id(o1), id(o2), id(o5))
    assert not_mid.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert not_mid.values("group.bg.throttled_steps") == [0, 0, 3, 0]
    assert not_mid.values("free_kb") == [2_700, 2_700, 2_900, 3_200]

    # 7) 报错：文本 / 正则对数值指标；未知指标；空结果文案；原网格不变
    assert (
        _val_err(lambda: res.filter_grid(("free_kb", "contains", "27")))
        == "指标 'free_kb' 的取值 2700 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: res.filter_grid(("group.bg.throttled_steps", "regex", "3")))
        == "指标 'group.bg.throttled_steps' 的取值 0 不是字符串，不能用 regex"
    )
    assert (
        _val_err(lambda: res.filter_grid(("bogus", "between", (0, 1))))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert (
        _val_err(lambda: res.filter_grid(("free_kb", "between", (9_000, 9_999))))
        == "按指标条件 free_kb between [9000, 9999] 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert len(res) == 6
    assert _ids(res.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    assert res.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}

    # ---- 走查 P ----
    res_p = _walk_p_grid()
    assert len(res_p) == 6
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert res_p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = res_p.points

    # 8) oom_kills_total between [1, 1] → P2 / P3；app.max 轴收窄到 (1300,)
    oom = res_p.filter_grid(("oom_kills_total", "between", (1, 1)))
    assert isinstance(oom, MemcgWhatIfResult) and oom is not res_p
    assert _ids(oom.points) == (id(p2), id(p3))
    assert oom.axis_names == res_p.axis_names
    assert oom.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert oom.values("oom_kills_total") == [1, 1]
    assert oom.values("first_oom_kill_step") == [3, 3]
    assert oom.values("free_kb") == [3_450, 3_475]

    # 9) None 派生指标 first_oom_kill_step between [1, 3] → 只留 P2 / P3（None 不匹配、不报错）
    first_oom = res_p.filter_grid(("first_oom_kill_step", "between", (1, 3)))
    assert _ids(first_oom.points) == (id(p2), id(p3))
    assert first_oom.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert first_oom.values("first_oom_kill_step") == [3, 3]
    assert first_oom.values("oom_kills_total") == [1, 1]

    # 10) free_kb between [3250, 3375] → P0 / P1 / P4 / P5；app.max 轴收窄到 (0, 1600)
    mid_free = res_p.filter_grid(("free_kb", "between", (3_250, 3_375)))
    assert _ids(mid_free.points) == (id(p0), id(p1), id(p4), id(p5))
    assert mid_free.axis_values == {APP_MAX: (0, 1_600), CR: (2.0, 4.0)}
    assert mid_free.values("free_kb") == [3_250, 3_375, 3_250, 3_375]
    assert mid_free.values("oom_kills_total") == [0, 0, 0, 0]

    # 11) all(oom between [0, 1], not(first_oom between [1, 3])) → 未 OOM 的 P0 / P1 / P4 / P5
    no_oom = res_p.filter_grid(
        {
            "all": [
                ("oom_kills_total", "between", (0, 1)),
                {"not": ("first_oom_kill_step", "between", (1, 3))},
            ]
        }
    )
    assert _ids(no_oom.points) == (id(p0), id(p1), id(p4), id(p5))
    assert no_oom.axis_values == {APP_MAX: (0, 1_600), CR: (2.0, 4.0)}
    assert no_oom.values("oom_kills_total") == [0, 0, 0, 0]
    assert no_oom.values("first_oom_kill_step") == [None, None, None, None]

    # 12) 报错 / 空结果 / 原网格不变
    assert (
        _val_err(lambda: res_p.filter_grid(("free_kb", "contains", "32")))
        == "指标 'free_kb' 的取值 3250 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: res_p.filter_grid(("oom_kills_total", "startswith", "1")))
        == "指标 'oom_kills_total' 的取值 0 不是字符串，不能用 startswith"
    )
    assert (
        _val_err(lambda: res_p.filter_grid(("bogus", "between", (0, 1))))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert (
        _val_err(lambda: res_p.filter_grid(("oom_kills_total", "between", (5, 9))))
        == "按指标条件 oom_kills_total between [5, 9] 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert len(res_p) == 6
    assert _ids(res_p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert res_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}


# ---------------------------------------------------------------------------
# GG：走查 G 4 行 CostBenefitReport
# ---------------------------------------------------------------------------


def test_sugar_filter_on_cost_benefit_report_walkthrough_g():
    """走查 GG：走查 G 4 行报告 —— peak_some / backpressure_steps / compress_ms 的区间与布尔组合、轴收窄、报错。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) peak_some between [23.0, 26.0] → A / B；some 轴收窄到 (6.0,)
    low_peak = cb.filter_grid(("peak_some", "between", (23.0, 26.0)))
    assert isinstance(low_peak, CostBenefitReport) and low_peak is not cb
    assert _ids(low_peak.rows) == (id(r0), id(r1))
    assert _ids(low_peak.grid.points) == (id(g0), id(g1))
    assert low_peak.some_thresholds == (6.0,)
    assert low_peak.swap_cost_some_per_mb == (0.0, 2.56)
    assert low_peak.grid.axis_values == {SOME: (6.0,), SWAP_COST_CB: (0.0, 2.56)}
    assert [r.peak_some for r in low_peak.rows] == [23.0, 26.0]
    assert [r.backpressure_steps for r in low_peak.rows] == [2, 2]
    assert len(low_peak) == 2

    # 2) backpressure_steps >= 2（单边，节点写法）→ A / B
    high_steps = cb.filter_grid(MetricBetween("backpressure_steps", 2, None))
    assert _ids(high_steps.rows) == (id(r0), id(r1))
    assert _ids(high_steps.grid.points) == (id(g0), id(g1))
    assert high_steps.some_thresholds == (6.0,)
    assert high_steps.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in high_steps.rows] == [2, 2]
    assert [r.backpressure_compress_ms for r in high_steps.rows] == [4.0, 4.0]

    # 3) compress_ms 全 6.0：between [6.0, 6.0] → 全部 4 行，两轴取值都保留
    all_rows = cb.filter_grid(("compress_ms", "between", (6.0, 6.0)))
    assert _ids(all_rows.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _ids(all_rows.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert all_rows.some_thresholds == (6.0, 20.0)
    assert all_rows.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.compress_ms for r in all_rows.rows] == [6.0, 6.0, 6.0, 6.0]

    # 4) OR：peak_some between [23, 23] 或 between [33, 33] → A / D；两轴都用满
    either = cb.filter_grid(
        {
            "any": [
                ("peak_some", "between", (23.0, 23.0)),
                ("peak_some", "between", (33.0, 33.0)),
            ]
        }
    )
    assert _ids(either.rows) == (id(r0), id(r3))
    assert _ids(either.grid.points) == (id(g0), id(g3))
    assert either.some_thresholds == (6.0, 20.0)
    assert either.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in either.rows] == [23.0, 33.0]

    # 5) NOT：非(backpressure_steps between [2, 2]) → C / D；some 轴收窄到 (20.0,)
    not_two = cb.filter_grid({"not": ("backpressure_steps", "between", (2, 2))})
    assert _ids(not_two.rows) == (id(r2), id(r3))
    assert _ids(not_two.grid.points) == (id(g2), id(g3))
    assert not_two.some_thresholds == (20.0,)
    assert not_two.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in not_two.rows] == [1, 1]
    assert [r.peak_some for r in not_two.rows] == [30.0, 33.0]

    # 6) 轴快照字段也可以当区间指标：some_threshold between [6.0, 20.0] → 全部；between [None, 6.0] → A / B
    by_some = cb.filter_grid(("some_threshold", "between", (6.0, 20.0)))
    assert _ids(by_some.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert by_some.some_thresholds == (6.0, 20.0)
    some_low = cb.filter_grid({"metric": "some_threshold", "op": "between", "value": (None, 6.0)})
    assert _ids(some_low.rows) == (id(r0), id(r1))
    assert _ids(some_low.grid.points) == (id(g0), id(g1))
    assert some_low.some_thresholds == (6.0,)
    assert some_low.swap_cost_some_per_mb == (0.0, 2.56)

    # 7) 报错：文本 / 正则对数值指标；未知指标；非数值字段；空结果文案
    assert (
        _val_err(lambda: cb.filter_grid(("backpressure_steps", "contains", "2")))
        == "指标 'backpressure_steps' 的取值 2.0 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: cb.filter_grid(("compress_ms", "regex", "6")))
        == "指标 'compress_ms' 的取值 6.0 不是字符串，不能用 regex"
    )
    assert (
        _val_err(lambda: cb.filter_grid(("bogus", "between", (0, 1))))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(("zram_compress_order", "between", (0, 1))))
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(("peak_some", "between", (90, 99))))
        == "按指标条件 peak_some between [90, 99] 过滤后没有任何行（当前报告共 4 行）"
    )
    assert _val_err(lambda: cb.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 8) 原报告不变
    assert len(cb) == 4
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert _ids(cb.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))


# ---------------------------------------------------------------------------
# GH：走查 Q 12 行 MemcgCostBenefitReport
# ---------------------------------------------------------------------------


def test_sugar_filter_on_memcg_cost_benefit_report_walkthrough_q():
    """走查 GH：走查 Q 12 行报告 —— free_floor_kb / compress_ms / total_reclaimed_kb 的区间与组合过滤。"""
    mq = _walk_q_report()
    assert len(mq) == 12
    assert isinstance(mq, MemcgCostBenefitReport)
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.free_floor_kb for r in mq.rows] == [
        2_700, 2_700, 2_700, 2_700, 2_900, 2_900,
        3_350, 3_350, 2_900, 2_900, 3_200, 3_200,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    R = mq.rows
    GP = mq.grid.points

    # 1) free_floor_kb between [3350, 3350] → 行 6 / 7；high / zram 轴都收窄到 (1000,)
    best_floor = mq.filter_grid(("free_floor_kb", "between", (3_350, 3_350)))
    assert isinstance(best_floor, MemcgCostBenefitReport) and best_floor is not mq
    assert _ids(best_floor.rows) == (id(R[6]), id(R[7]))
    assert _ids(best_floor.grid.points) == (id(GP[6]), id(GP[7]))
    assert best_floor.high_kb == (1_000,)
    assert best_floor.zram_limit_kb == (1_000,)
    assert best_floor.compress_ms_per_mb == (0.0, 5.12)
    assert best_floor.grid.axis_values == {
        "group.bg.high_kb": (1_000,),
        "memcg.zram_limit_kb": (1_000,),
        "memcg.compress_ms_per_mb": (0.0, 5.12),
    }
    assert [r.free_floor_kb for r in best_floor.rows] == [3_350, 3_350]
    assert len(best_floor) == 2

    # 2) compress_ms between [3.0, 4.5]（映射 + list 值）→ 行 7 (4.5) / 行 11 (3.0)
    comp = mq.filter_grid({"metric": "compress_ms", "op": "between", "value": [3.0, 4.5]})
    assert _ids(comp.rows) == (id(R[7]), id(R[11]))
    assert _ids(comp.grid.points) == (id(GP[7]), id(GP[11]))
    assert comp.high_kb == (1_000, 1_600)
    assert comp.zram_limit_kb == (1_000,)
    assert comp.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in comp.rows] == [4.5, 3.0]
    assert [r.free_floor_kb for r in comp.rows] == [3_350, 3_200]
    assert len(comp) == 2

    # 3) total_reclaimed_kb 单点区间 [0, 0]（节点写法）→ 行 0 ~ 3；high 轴收窄到 (0,)
    zero = mq.filter_grid(MetricBetween("total_reclaimed_kb", 0, 0))
    assert _ids(zero.rows) == (id(R[0]), id(R[1]), id(R[2]), id(R[3]))
    assert _ids(zero.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]), id(GP[3]))
    assert zero.high_kb == (0,)
    assert zero.zram_limit_kb == (0, 1_000)
    assert zero.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in zero.rows] == [0, 0, 0, 0]
    assert [r.free_floor_kb for r in zero.rows] == [2_700, 2_700, 2_700, 2_700]
    assert len(zero) == 4

    # 4) 单边开界：total_reclaimed_kb >= 1100 → 行 6 / 7；<= 200 → 行 0 ~ 5、8、9（8 行）
    most = mq.filter_grid(("total_reclaimed_kb", "between", (1_100, None)))
    assert _ids(most.rows) == (id(R[6]), id(R[7]))
    assert _ids(most.grid.points) == (id(GP[6]), id(GP[7]))
    assert most.high_kb == (1_000,)
    assert most.zram_limit_kb == (1_000,)
    assert most.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in most.rows] == [1_100, 1_100]
    few = mq.filter_grid(("total_reclaimed_kb", "between", (None, 200)))
    assert _ids(few.rows) == tuple(id(R[i]) for i in (0, 1, 2, 3, 4, 5, 8, 9))
    assert _ids(few.grid.points) == tuple(id(GP[i]) for i in (0, 1, 2, 3, 4, 5, 8, 9))
    assert few.high_kb == (0, 1_000, 1_600)
    assert few.zram_limit_kb == (0, 1_000)
    assert few.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in few.rows] == [0, 0, 0, 0, 200, 200, 200, 200]
    assert len(few) == 8

    # 5) 组合：all(compress_ms between [3.0, 4.5], not(compress_ms between [4.5, 4.5])) → 只剩行 11 (3.0)
    nested = mq.filter_grid(
        {
            "all": [
                ("compress_ms", "between", (3.0, 4.5)),
                {"not": ("compress_ms", "between", (4.5, 4.5))},
            ]
        }
    )
    assert _ids(nested.rows) == (id(R[11]),)
    assert _ids(nested.grid.points) == (id(GP[11]),)
    assert nested.high_kb == (1_600,)
    assert nested.zram_limit_kb == (1_000,)
    assert nested.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in nested.rows] == [3.0]
    assert len(nested) == 1

    # 6) 报错：文本 / 正则对数值指标；未知指标（含网格规范轴名）；空结果文案；原报告不变
    assert (
        _val_err(lambda: mq.filter_grid(("free_floor_kb", "contains", "33")))
        == "指标 'free_floor_kb' 的取值 2700 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: mq.filter_grid(("compress_ms", "regex", "4")))
        == "指标 'compress_ms' 的取值 0.0 不是字符串，不能用 regex"
    )
    assert (
        _val_err(lambda: mq.filter_grid(("bogus", "between", (0, 1))))
        == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: mq.filter_grid(("group.bg.high_kb", "between", (0, 1))))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert (
        _val_err(lambda: mq.filter_grid(("compress_ms", "between", (9.0, 10.0))))
        == "按指标条件 compress_ms between [9.0, 10.0] 过滤后没有任何行（当前报告共 12 行）"
    )
    assert _val_err(lambda: mq.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(mq) == 12
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    assert _ids(mq.rows) == tuple(id(R[i]) for i in range(12))
    assert _ids(mq.grid.points) == tuple(id(GP[i]) for i in range(12))


# ---------------------------------------------------------------------------
# GI：整机联动 what-if CP 与代价-收益报告 DI
# ---------------------------------------------------------------------------


def test_sugar_filter_on_global_whatif_and_report():
    """走查 GI：整机联动 CP 2×2 网格与 DI 3 行报告 —— 区间 / None / criteria 叠加 / 链式 / 报错。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills between [1, 1] → 末两点 (850, 0) / (850, 1000)；min_adj 轴收窄到 (850,)
    few = res.filter_grid(("lmkd_kills", "between", (1, 1)))
    assert isinstance(few, MemcgGlobalWhatIfResult) and few is not res
    assert _ids(few.points) == (id(pts[2]), id(pts[3]))
    assert few.axis_names == res.axis_names
    assert few.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert _cp_params(few) == [(850, 0), (850, 1000)]
    assert few.values("lmkd_kills") == [1, 1]
    assert few.values("lmkd_blocked_steps") == [3, 3]
    assert few.values("first_under_min_step") == [1, 1]

    # 2) lmkd_blocked_steps between [2, 3]（映射写法）→ 后三点
    blocked = res.filter_grid(
        {"metric": "lmkd_blocked_steps", "op": "between", "value": (2, 3)}
    )
    assert _ids(blocked.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert blocked.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert _cp_params(blocked) == [(800, 1000), (850, 0), (850, 1000)]
    assert blocked.values("lmkd_blocked_steps") == [2, 3, 3]
    assert blocked.values("lmkd_kills") == [2, 1, 1]

    # 3) first_under_min_step between [1, 1]（节点写法）：None 点 (800, 0) 不匹配、不报错
    under = res.filter_grid(MetricBetween("first_under_min_step", 1, 1))
    assert _ids(under.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert under.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert _cp_params(under) == [(800, 1000), (850, 0), (850, 1000)]
    assert under.values("first_under_min_step") == [1, 1, 1]

    # 4) NOT：非(first_under_min_step between [1, 1]) → 只剩 None 点 (800, 0)
    only_none = res.filter_grid({"not": ("first_under_min_step", "between", (1, 1))})
    assert _ids(only_none.points) == (id(pts[0]),)
    assert only_none.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0,)}
    assert _cp_params(only_none) == [(800, 0)]
    assert only_none.values("first_under_min_step") == [None]

    # 5) 组合：all(kills between [1, 2], not(blocked between [3, 3])) → (800, 0) / (800, 1000)
    both = res.filter_grid(
        {
            "all": [
                ("lmkd_kills", "between", (1, 2)),
                {"not": ("lmkd_blocked_steps", "between", (3, 3))},
            ]
        }
    )
    assert _ids(both.points) == (id(pts[0]), id(pts[1]))
    assert both.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1000)}
    assert _cp_params(both) == [(800, 0), (800, 1000)]
    assert both.values("lmkd_blocked_steps") == [0, 2]
    assert both.values("lmkd_kills") == [2, 2]

    # 6) 语法糖与 criteria 叠加：先按 min_adj=850 切片，再 blocked between [2, 3] → 两点皆 3
    with_criteria = res.filter_grid(
        ("lmkd_blocked_steps", "between", (2, 3)), criteria={MIN_ADJ: 850}
    )
    assert _ids(with_criteria.points) == (id(pts[2]), id(pts[3]))
    assert with_criteria.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert _cp_params(with_criteria) == [(850, 0), (850, 1000)]
    assert with_criteria.values("lmkd_blocked_steps") == [3, 3]

    # 7) 报错：文本 / 正则对数值指标；未知指标；空结果文案（整机 what-if 用「当前子网格共 N 个点」）
    assert (
        _val_err(lambda: res.filter_grid(("lmkd_kills", "contains", "2")))
        == "指标 'lmkd_kills' 的取值 2 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: res.filter_grid(("lmkd_blocked_steps", "regex", "0")))
        == "指标 'lmkd_blocked_steps' 的取值 0 不是字符串，不能用 regex"
    )
    assert (
        _val_err(lambda: res.filter_grid(("no_such_metric", "between", (0, 1))))
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(lambda: res.filter_grid(("lmkd_kills", "between", (5, 9))))
        == "按指标条件 lmkd_kills between [5, 9] 过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )

    # 8) 原网格不被修改
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert res.values("lmkd_kills") == [2, 2, 1, 1]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _ct_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.grid.values("under_min_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    R = rep.rows
    GP = rep.grid.points

    # 9) lmkd_kills between [2, 2] → 行 0 / 行 1；timeout 轴收窄到 (0, 1000)
    kills2 = rep.filter_grid(("lmkd_kills", "between", (2, 2)))
    assert isinstance(kills2, MemcgGlobalCostBenefitReport) and kills2 is not rep
    assert len(kills2) == 2
    assert _ids(kills2.rows) == (id(R[0]), id(R[1]))
    assert _ids(kills2.grid.points) == (id(GP[0]), id(GP[1]))
    assert kills2.grid is not rep.grid
    assert kills2.lmkd_kill_timeout_ms == (0, 1000)
    assert kills2.low_kb == (500,)
    assert kills2.protect_low == (True,)
    assert kills2.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1000)}
    assert kills2.grid.values("lmkd_kills") == [2, 2]
    assert kills2.grid.values("lmkd_blocked_steps") == [0, 2]
    assert [r.lmkd_blocked_steps for r in kills2.rows] == [0, 2]

    # 10) lmkd_blocked_steps between [2, 3]（映射 + list 值）→ 行 1 / 行 2
    blk = rep.filter_grid(
        {"metric": "lmkd_blocked_steps", "op": "between", "value": [2, 3]}
    )
    assert _ids(blk.rows) == (id(R[1]), id(R[2]))
    assert _ids(blk.grid.points) == (id(GP[1]), id(GP[2]))
    assert blk.lmkd_kill_timeout_ms == (1000, 2000)
    assert blk.low_kb == (500,) and blk.protect_low == (True,)
    assert blk.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1000, 2000)}
    assert [r.lmkd_blocked_steps for r in blk.rows] == [2, 3]
    assert [r.lmkd_kills for r in blk.rows] == [2, 1]

    # 11) under_min_steps between [0, 0]（节点写法）→ 行 0；timeout 轴收窄到 (0,)
    zero = rep.filter_grid(MetricBetween("under_min_steps", 0, 0))
    assert _ids(zero.rows) == (id(R[0]),)
    assert _ids(zero.grid.points) == (id(GP[0]),)
    assert zero.lmkd_kill_timeout_ms == (0,)
    assert zero.low_kb == (500,) and zero.protect_low == (True,)
    assert zero.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0,)}
    assert zero.grid.values("under_min_steps") == [0]
    assert zero.grid.values("lmkd_kills") == [2]

    # 12) 链式：在 blk 子报告上再过滤 all(blocked between [1, 3], not(blocked_kill_timeout between [3, 3])) → 行 1
    chained = blk.filter_grid(
        {
            "all": [
                ("lmkd_blocked_steps", "between", (1, 3)),
                {"not": ("lmkd_blocked_kill_timeout", "between", (3, 3))},
            ]
        }
    )
    assert chained is not blk
    assert _ids(chained.rows) == (id(R[1]),)
    assert _ids(chained.grid.points) == (id(GP[1]),)
    assert chained.lmkd_kill_timeout_ms == (1000,)
    assert chained.low_kb == (500,) and chained.protect_low == (True,)
    assert chained.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1000,)}
    assert chained.grid.values("lmkd_blocked_steps") == [2]

    # 13) 报错：文本 / 正则对数值指标；未知指标（含不在行摘要的 first_under_min_step）；空结果文案；原报告不变
    assert (
        _val_err(lambda: rep.filter_grid(("lmkd_kills", "contains", "2")))
        == "指标 'lmkd_kills' 的取值 2 不是字符串，不能用 contains"
    )
    assert (
        _val_err(lambda: rep.filter_grid(("lmkd_blocked_steps", "regex", "0")))
        == "指标 'lmkd_blocked_steps' 的取值 0 不是字符串，不能用 regex"
    )
    assert (
        _val_err(lambda: rep.filter_grid(("bogus", "between", (0, 1))))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(("first_under_min_step", "between", (0, 1))))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(("lmkd_kills", "between", (5, 9))))
        == "按指标条件 lmkd_kills between [5, 9] 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(lambda: rep.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(rep) == 3
    assert [r.lmkd_kills for r in rep.rows] == [2, 2, 1]
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1000, 2000)}
