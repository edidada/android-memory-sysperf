"""过滤表达式的取模 / 幂 / 一元负号算术子表达式自测（7.50；knowledge/04 第 4.35 节）。

7.47 ~ 7.49 把过滤表达式扩展成「算术子表达式（`+ - * /`）+ 跨指标比较 + 八个标量函数 + 五个跨点聚合函数」，
但 7.47 / 7.48 / 7.49 三份报告 §6 遗留都还挂着「算术表达式缺取模 `%` / 幂 `**` / 一元负号」：
`kills % 2 == 0`（偶数击杀点）、`kills ** 2 >= 9`、`-kills <= -2`（击杀至少 2）、`-(reclaimed - 800) >= 200`
这类写法都写不出。7.50 在 `memcg_global_filter` 补齐三项：

- `FILTER_ARITH_OPS = ("+", "-", "*", "/", "%", "**")`：`%` 取模（右侧为 0 报 `算术表达式取模的除数不能为 0`，
  结果符号跟随除数：`-4.0 % 2 == 0.0`、`-2.5 % 2 == 1.5`、`2.5 % -2 == -1.5`）；`**` 幂（`_power_value`：底数 0 取
  负数次幂报 `算术表达式幂运算中底数 0 不能取负数次幂（指数 -1.0）`、负底数配非整数指数得复数报
  `算术表达式幂运算的结果不是实数（底数 -4.0，指数 0.5）`、溢出报 `算术表达式幂运算溢出（底数 4.0，指数 1000.0）`，
  `0.0 ** 0 == 1.0`、`(-1.0) ** 3 == -1.0`）；旧 `未知算术运算符` 文案的可选列表演进为
  `（可选: '+', '-', '*', '/', '%', '**'）`（旧测试的未知运算符示例从 `%` 换成 `//`）；
- frozen 节点 `MetricNeg(operand)`（一元负号）：`operand` 走 `_check_arith_operand`（7.47 报错文案不变），可套指标名 /
  数值 / `MetricBinary` / `MetricCall` / `MetricAggregate` / 另一个 `MetricNeg` 任意嵌套，也可作为算术操作数嵌进
  `MetricBinary` / `MetricCall` 实参与 `MetricCompare` 两侧；`normalize_filter` 对直接或嵌 `all` / `any` / 序列的
  `MetricNeg` 报 `算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较`；
- 求值：`_arith_value` 新增 `MetricNeg` 分支 `-_arith_value(operand, ...)`（`aggregates` 逐层透传，`-avg(kills)` 先在
  候选点集上求 `avg(kills)` 再取负）；`_collect_arith_aggregates` 递归进 `MetricNeg.operand`；
- 描述：`_describe_arith(MetricNeg)` → `-` + 内层描述，内层是 `MetricNeg` 或负数值时加圆括号（`-(-kills)`、`-(-2.5)`），
  其余直接拼接（`-kills`、`-(kills + 1)`、`-abs(kills)`、`-avg(kills)`、`-2.5`）；`%` / `**` 仍按 `MetricBinary`
  写成 `(kills % 2)`、`(steps ** 2)`；
- 六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即支持，六个模块同样导出 `MetricNeg`；`FILTER_OPS` / 语法糖 /
  `MetricWhere` / `normalize_where` / 7.47 ~ 7.49 其余报错文案不变。

走查 HE ~ HI：
- HE 纯层：`FILTER_ARITH_OPS` 六元组、六个模块导出同一 `MetricNeg`；`MetricNeg` 构造 / 字段 / eq / hash / 任意嵌套与
  全部校验报错（空指标名、`bool`、`NaN` / `inf`、`None` / 其它节点 / 列表）；`%` / `**` 构造与未知运算符新文案；
  7.54 起 `MetricAggregate` 的输入也可以是 `MetricNeg` / `MetricBinary` / `MetricCall` 逐点表达式（详见 `test_filter_agg_expr_input.py`），
  非法操作数仍由 `MetricNeg` 自身报错；`normalize_filter` 对 `MetricNeg` 直接 / 嵌 `all` / 经 `check_filter_expr` 被拒
  （`-kills`、`-(kills + 1)`、`-(-kills)`、`-abs(kills)`、`-avg(kills)`、`-2.5`、`-(-2.5)`），`MetricCompare` 两侧带
  `MetricNeg` 原样放行与双重取反归一；`normalize_where` 仍拒绝 `MetricNeg`（旧不支持文案）；`describe_filter` 的
  `MetricNeg` / `%` / `**` 描述；`filter_by_metrics` 的 `%`（正负被除数 / 除数、嵌套加法）、`**`（平方 / 0 次 / 分数 /
  负指数 / 负底数整数指数）、`MetricNeg`（指标 / 二元式 / 双重取负 / 函数 / 聚合 / 常量 / 嵌套 `%` / `!= -0.0`）与
  结合聚合（`-kills <= -avg(kills)`、`kills >= (-min(free) * 2)`）的过滤结果；`compute_aggregates` 穿过 `MetricNeg`
  的收集顺序与去重；求值报错（模零 / `== -0.0` 除数 / 0 的负数次幂 / 复数结果 / 溢出 / `None` / `bool` / 非数值 / `NaN` /
  未知指标）；OR / AND 短路；原表不变；
- HF 走查 D 2×2 `lmkd_whatif.WhatIfResult.filter_grid`（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、
  `backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`）——`-kills <= -1`、`kills ** 2 == 1`、
  `reclaimed_file_kb % 400 == 0`、`backpressure_steps % 2 == 0`（全留）、`-(reclaimed_file_kb - 800) >= 200`、
  `all(kills >= 1, -backpressure_steps <= 0)`、`any(kills ** 2 == 1, reclaimed_file_kb % 400 == 0)`、四种写法等价、
  空结果文案（`(kills ** 2) > 9`、`-kills > 0`）、`first_kill_step` 的 `None` 报错、未知指标 / 旧写法 / 原网格不变；
- HG 走查 O 6 点与走查 P 6 点 `memcg_whatif.MemcgWhatIfResult.filter_grid`：`throttled_steps % 2 == 0` →
  O0/O1/O4/O5、`-throttled_steps <= -2` → O2/O4、`throttled_steps ** 2 >= 4` → O2/O4、`swapped_kb ** 0.5 >= 30` →
  O3、`-(free_kb - 3 000) >= 300` → O0/O1；走查 P `free_kb % 2 == 0` → P0/P2/P4、`-free_kb >= -3 300` → P0/P4、
  `oom_kills_total ** 2 == 1` → P2/P3、`oom_kills_total % 2 == 1` → P2/P3、序列 `[oom_kills_total >= 1,
  free_kb % 50 == 0]` → P2、`first_oom_kill_step` 的 `None` 报错、空结果文案（`(oom_kills_total ** 2) > 9`）/ 未知指标 /
  空条件 / 原网格不变；
- HH 走查 G 4 行 `cost_benefit.CostBenefitReport.filter_grid`（`peak_some [23.0, 26.0, 30.0, 33.0]`、
  `backpressure_steps [2, 2, 1, 1]`）——`peak_some % 3 == 0` → C/D、`-(peak_some - 20) >= -11` → A/B/C、
  `backpressure_steps ** 2 == 4` → A/B、`any(backpressure_steps <= 1, -peak_some == -30)` → C/D 与 `not(backpressure_steps ** 2 == 4)`
  → C/D、空结果文案 `-peak_some > -1`、未知指标 / `zram_compress_order = 'adj'` / 旧写法 / 原报告不变；走查 Q 12 行
  `memcg_cost_benefit.MemcgCostBenefitReport.filter_grid`（`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`total_reclaimed_kb
  [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`）——`compress_ms % 2 == 1` → 行 11、`compress_ms ** 2 >= 9`
  → 行 7/11、`-(compress_ms - 6) <= 1.5` → 行 7、`-total_reclaimed_kb <= -800` → 行 6/7/10/11、`compress_ms % 1.5 == 0`
  → 全 12 行、空结果 / 未知指标 / 空条件 / 原报告不变；
- HI 整机联动两层：what-if CP 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step
  [None, 1, 1, 1]`）——`lmkd_kills % 2 == 0` → 前两点、`-lmkd_blocked_steps <= -3` → 后两点、`lmkd_kills ** 2 >= 4`
  → 前两点、`%` + `criteria={TIMEOUT: 1000}` 叠加、`-(lmkd_kills * 2) >= -3` → 后两点、只给轴条件 + `-lmkd_kills == -1`
  → 后两点、空条件、空结果文案（`(lmkd_kills ** 2) > 99`）、`first_under_min_step` 的 `None` 报错、未知指标、原网格不变；
  与代价-收益报告 DI 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`）——`lmkd_kills % 2 == 0` → 行 0/1、
  `-lmkd_blocked_steps <= -3` → 行 2、`lmkd_blocked_steps ** 2 >= 4` → 行 1/2、子报告 `not(lmkd_kills >= 2)` 链式 →
  行 2、空结果文案（`-lmkd_kills > -0.5`，原报告 3 行 / 子报告 1 行）、报错（未知指标 / `first_under_min_step`）、
  空条件、原报告不变。
"""
from types import SimpleNamespace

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
    FILTER_ARITH_OPS,
    FILTER_GRID_NO_CONDITIONS,
    FILTER_OPS,
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricNeg,
    MetricNot,
    MetricWhere,
    check_filter_expr,
    check_filter_where,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
    normalize_filter,
    normalize_where,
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

UNSUPPORTED_NEG = (
    "指标条件 MetricNeg(operand='kills') 不支持（支持 MetricWhere(metric, op, value)、"
    "三元组 (metric, op, value) 或 {\"metric\", \"op\", \"value\"} 映射）"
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
# 真实网格 / 报告夹具（与 test_filter_arith / test_filter_sugar 同口径）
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


# ---- 整机联动两层（7.29 走查 CI 底座，与 test_filter_arith / test_filter_sugar 同口径） ----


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


def _di_report():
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
# HE：纯层（MetricNeg / % / ** 的构造、求值、归一、描述、过滤）
# ---------------------------------------------------------------------------


def _arith_points():
    rows = [
        (
            "a",
            {
                "kills": 4,
                "steps": 2,
                "free": 10,
                "zero": 0,
                "flag": True,
                "text": "x",
                "nil": None,
                "nan": float("nan"),
            },
        ),
        (
            "b",
            {
                "kills": 0,
                "steps": 5,
                "free": 3,
                "zero": 0,
                "flag": False,
                "text": "y",
                "nil": None,
                "nan": float("nan"),
            },
        ),
        (
            "c",
            {
                "kills": 2.5,
                "steps": 2,
                "free": 5,
                "zero": 0,
                "flag": False,
                "text": "z",
                "nil": None,
                "nan": float("nan"),
            },
        ),
    ]
    return [SimpleNamespace(name=n, params={"n": n}, summary=s) for n, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def test_modpow_pure_layer():
    """走查 HE：取模 `%` / 幂 `**` / 一元负号 `MetricNeg` 的构造、求值、归一、描述与过滤纯层行为。"""
    # 1) 常量与六个模块导出同一对象
    assert FILTER_ARITH_OPS == ("+", "-", "*", "/", "//", "%", "**")
    assert FILTER_OPS == ("==", "!=", "<", "<=", ">", ">=")
    for op in FILTER_ARITH_OPS:
        assert op not in FILTER_OPS
    assert mgf.FILTER_ARITH_OPS == FILTER_ARITH_OPS
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        assert mod.MetricNeg is MetricNeg
        assert mod.MetricBinary is MetricBinary
        assert mod.MetricAggregate is MetricAggregate
    assert mgf.MetricNeg is MetricNeg

    # 2) MetricNeg 构造 / 字段 / eq / hash / 任意嵌套
    neg = MetricNeg("kills")
    assert neg.operand == "kills"
    assert MetricNeg("kills") == neg
    assert hash(MetricNeg("kills")) == hash(neg)
    assert len({MetricNeg("kills"), MetricNeg("kills")}) == 1
    assert MetricNeg(MetricNeg("kills")) != neg
    assert MetricNeg(MetricBinary("+", "kills", 1)).operand == MetricBinary("+", "kills", 1)
    assert MetricNeg(MetricNeg("kills")).operand == MetricNeg("kills")
    assert MetricNeg(MetricAggregate("avg", "kills")).operand == MetricAggregate("avg", "kills")
    assert MetricNeg(MetricCall("abs", "kills")).operand == MetricCall("abs", "kills")
    assert MetricNeg(2.5).operand == 2.5
    assert MetricNeg(-2.5).operand == -2.5
    assert MetricNeg(0).operand == 0
    assert MetricNeg(MetricBinary("**", MetricNeg("steps"), 2)).operand == MetricBinary(
        "**", MetricNeg("steps"), 2
    )

    # 3) MetricNeg 作为算术操作数嵌进 MetricBinary / MetricCall / MetricCompare
    assert MetricBinary("+", MetricNeg("kills"), 1).left == MetricNeg("kills")
    assert MetricBinary("**", MetricNeg("kills"), 2).left == MetricNeg("kills")
    assert MetricBinary("%", "kills", MetricNeg("steps")).right == MetricNeg("steps")
    assert MetricCall("abs", MetricNeg("kills")).args[0] == MetricNeg("kills")
    assert MetricCall("clamp", MetricNeg("kills"), 0, 1).args[0] == MetricNeg("kills")
    assert MetricCompare(MetricNeg("kills"), "<=", -2).left == MetricNeg("kills")
    assert MetricCompare("kills", ">=", MetricNeg(MetricAggregate("avg", "kills"))).right == (
        MetricNeg(MetricAggregate("avg", "kills"))
    )
    assert MetricCompare(MetricNeg(MetricNeg("kills")), "==", 2.5).left == MetricNeg(
        MetricNeg("kills")
    )

    # 4) 构造校验与报错文案（MetricNeg 沿用 7.47 文案）
    assert (
        _val_err(lambda: MetricNeg(""))
        == "算术表达式里的指标名必须是非空字符串，得到 ''"
    )
    assert _val_err(lambda: MetricNeg(True)) == "算术表达式操作数不能是 bool，得到 True"
    assert _val_err(lambda: MetricNeg(False)) == "算术表达式操作数不能是 bool，得到 False"
    assert (
        _val_err(lambda: MetricNeg(float("nan")))
        == "算术表达式操作数必须是有限数值，得到 nan"
    )
    assert (
        _val_err(lambda: MetricNeg(float("inf")))
        == "算术表达式操作数必须是有限数值，得到 inf"
    )
    assert (
        _val_err(lambda: MetricNeg(float("-inf")))
        == "算术表达式操作数必须是有限数值，得到 -inf"
    )
    assert (
        _val_err(lambda: MetricNeg(None))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )
    assert (
        _val_err(lambda: MetricNeg(MetricCompare("kills", ">=", 1)))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 MetricCompare(left='kills', op='>=', right=1)"
    )
    assert (
        _val_err(lambda: MetricNeg(["kills"]))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 ['kills']"
    )
    assert (
        _val_err(lambda: MetricNeg(MetricNeg(True)))
        == "算术表达式操作数不能是 bool，得到 True"
    )
    # 7.54 起 MetricNeg 可当聚合输入（逐点表达式）；非法操作数仍由 MetricNeg 自身报错
    neg_agg = MetricAggregate("avg", MetricNeg("kills"))
    assert neg_agg.metric == MetricNeg("kills")
    assert neg_agg == MetricAggregate("avg", MetricNeg("kills"))
    assert neg_agg != MetricAggregate("avg", "kills")
    assert (
        _val_err(lambda: MetricAggregate("avg", MetricNeg(None)))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )

    # 5) % / ** 构造：新运算符进 FILTER_ARITH_OPS，未知运算符文案列全六个
    assert MetricBinary("%", "kills", 2).op == "%"
    assert MetricBinary("**", "kills", 2).op == "**"
    assert MetricBinary("%", "kills", 2) == MetricBinary("%", "kills", 2)
    assert MetricBinary("**", MetricNeg("kills"), 2) == MetricBinary("**", MetricNeg("kills"), 2)
    for op in FILTER_ARITH_OPS:
        assert MetricBinary(op, "kills", 1).op == op
    assert (
        _val_err(lambda: MetricBinary("=", "kills", 1))
        == "未知算术运算符 '='（可选: '+', '-', '*', '/', '//', '%', '**'）"
    )
    assert (
        _val_err(lambda: MetricBinary("^", "kills", 2))
        == "未知算术运算符 '^'（可选: '+', '-', '*', '/', '//', '%', '**'）"
    )
    assert (
        _val_err(lambda: MetricBinary("%", "kills", True))
        == "算术表达式操作数不能是 bool，得到 True"
    )
    assert (
        _val_err(lambda: MetricBinary("**", "kills", float("nan")))
        == "算术表达式操作数必须是有限数值，得到 nan"
    )
    assert (
        _val_err(lambda: MetricBinary("**", "kills", MetricWhere("kills", ">=", 1)))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 MetricWhere(metric='kills', op='>=', value=1)"
    )

    # 6) normalize_filter / check_filter_expr：MetricNeg 不能直接当条件
    assert (
        _val_err(lambda: normalize_filter(MetricNeg("kills")))
        == "算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: check_filter_expr(MetricNeg("kills")))
        == "算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: MetricAll((MetricNeg("kills"),)))
        == "算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(MetricBinary("+", "kills", 1))))
        == "算术节点 -(kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(MetricNeg("kills"))))
        == "算术节点 -(-kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(MetricCall("abs", "kills"))))
        == "算术节点 -abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(MetricAggregate("avg", "kills"))))
        == "算术节点 -avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(2.5)))
        == "算术节点 -2.5 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(-2.5)))
        == "算术节点 -(-2.5) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    # 正路径：MetricCompare 两侧带 MetricNeg / % / ** 原样放行；双重取反归一；序列隐式 AND
    cmp_neg = MetricCompare(MetricNeg("kills"), "<=", -2)
    cmp_mod = MetricCompare(MetricBinary("%", "kills", 2), "==", 0)
    cmp_pow = MetricCompare(MetricBinary("**", "steps", 2), ">=", 9)
    assert normalize_filter(cmp_neg) == cmp_neg
    assert normalize_filter(cmp_mod) == cmp_mod
    assert normalize_filter(cmp_pow) == cmp_pow
    assert normalize_filter(MetricNot(MetricNot(cmp_neg))) == cmp_neg
    assert normalize_filter({"not": cmp_neg}) == MetricNot(cmp_neg)
    assert normalize_filter([cmp_mod, cmp_neg]) == MetricAll((cmp_mod, cmp_neg))
    neg_vs_neg = MetricCompare(MetricNeg("kills"), ">=", MetricNeg("steps"))
    assert normalize_filter([neg_vs_neg]) == neg_vs_neg
    assert normalize_filter(("kills", ">=", 2)) == MetricWhere("kills", ">=", 2)
    assert normalize_where(("kills", ">=", 2)) == (MetricWhere("kills", ">=", 2),)
    # 旧契约：normalize_where / check_filter_where 仍拒绝 MetricNeg（旧不支持文案）
    assert _val_err(lambda: normalize_where(MetricNeg("kills"))) == UNSUPPORTED_NEG
    assert _val_err(lambda: check_filter_where(MetricNeg("kills"))) == UNSUPPORTED_NEG
    assert normalize_filter(None) is None
    assert normalize_filter([]) is None
    assert describe_filter(None) == "（空）"

    # 7) describe_filter / _describe_arith：MetricNeg 与 % / ** 的描述
    assert describe_filter(cmp_neg) == "-kills <= -2"
    assert describe_filter(MetricCompare(MetricNeg(MetricBinary("+", "kills", 1)), ">=", 0)) == (
        "-(kills + 1) >= 0"
    )
    # 7.62：describe_filter 先 normalize_filter 再描述，双重取反归一即消去 → kills == 2
    assert describe_filter(MetricCompare(MetricNeg(MetricNeg("kills")), "==", 2)) == (
        "kills == 2"
    )
    assert describe_filter(MetricCompare(MetricNeg(MetricCall("abs", "kills")), ">=", 0)) == (
        "-abs(kills) >= 0"
    )
    assert describe_filter(MetricCompare(MetricNeg(MetricAggregate("avg", "kills")), "<", 0)) == (
        "-avg(kills) < 0"
    )
    assert describe_filter(MetricCompare(MetricNeg(2.5), "<", 0)) == "-2.5 < 0"
    assert describe_filter(MetricCompare(MetricNeg(-2.5), ">", 0)) == "2.5 > 0"
    assert describe_filter(MetricCompare(MetricNeg(0), "==", 0)) == "-0.0 == 0"
    assert describe_filter(MetricCompare(MetricNeg(-0.0), "==", 0)) == "0.0 == 0"
    assert describe_filter(cmp_mod) == "(kills % 2) == 0"
    assert describe_filter(cmp_pow) == "(steps ** 2) >= 9"
    assert describe_filter(MetricCompare(MetricBinary("**", MetricNeg("kills"), 2), ">=", 4)) == (
        "(-kills ** 2) >= 4"
    )
    # 7.62：右侧双重取反归一即消去 → -kills == steps
    assert describe_filter(
        MetricCompare(MetricNeg("kills"), "==", MetricNeg(MetricNeg("steps")))
    ) == "-kills == steps"
    assert describe_filter(
        MetricCompare("kills", ">=", MetricBinary("*", MetricNeg(MetricAggregate("min", "free")), 2))
    ) == "kills >= (-min(free) * 2)"
    assert describe_filter(
        MetricCompare(
            MetricBinary("+", MetricNeg(MetricAggregate("avg", "kills")), MetricAggregate("avg", "kills")),
            "==",
            0,
        )
    ) == "(-avg(kills) + avg(kills)) == 0"
    assert describe_filter([cmp_mod, cmp_neg]) == "(kills % 2) == 0 且 -kills <= -2"
    assert describe_filter({"not": cmp_neg}) == "非(-kills <= -2)"
    assert (
        describe_filter({"any": [cmp_pow, MetricCompare(MetricNeg("free"), ">=", -5)]})
        == "(steps ** 2) >= 9 或 -free >= -5"
    )

    # 8) filter_by_metrics：% / ** / MetricNeg 的求值
    points = _arith_points()
    a, b, c = points

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    def names(kept):
        return [p.name for p in kept]

    # 取模：正被除数 / 负被除数（符号跟随除数）/ 非整数余数 / 嵌套加法
    assert names(keep(MetricCompare(MetricBinary("%", "kills", 2), "==", 0))) == ["a", "b"]
    assert names(keep(MetricCompare(MetricBinary("%", "kills", 2), "==", 0.5))) == ["c"]
    assert names(keep(MetricCompare(MetricBinary("%", "steps", 2), "==", 1))) == ["b"]
    assert names(keep(MetricCompare(MetricBinary("%", MetricNeg("kills"), 2), "==", 0))) == [
        "a",
        "b",
    ]
    assert names(keep(MetricCompare(MetricBinary("%", MetricNeg("kills"), 2), "==", 1.5))) == ["c"]
    assert names(keep(MetricCompare(MetricBinary("%", "kills", -2), "==", -1.5))) == ["c"]
    assert names(
        keep(MetricCompare(MetricBinary("%", MetricBinary("+", "kills", "steps"), 3), "==", 0))
    ) == ["a"]
    # 幂：平方 / 0 次（0 ** 0 == 1）/ 分数指数 / 负指数 / 负底数整数指数
    assert names(keep(MetricCompare(MetricBinary("**", "steps", 2), ">=", 9))) == ["b"]
    assert names(keep(MetricCompare(MetricBinary("**", "steps", 0), "==", 1))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricBinary("**", "zero", 0), "==", 1))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricBinary("**", "kills", 0.5), ">=", 2))) == ["a"]
    assert names(keep(MetricCompare(MetricBinary("**", "steps", -1), "==", 0.5))) == ["a", "c"]
    assert names(keep(MetricCompare(MetricBinary("**", 2, MetricNeg("steps")), ">=", 0.25))) == [
        "a",
        "c",
    ]
    assert names(keep(MetricCompare(MetricBinary("**", MetricNeg("kills"), 3), "<=", -64))) == [
        "a"
    ]
    assert names(
        keep(MetricCompare(MetricBinary("**", MetricBinary("-", "steps", 3), 2), "==", 4))
    ) == ["b"]
    # 一元负号：指标 / 二元式 / 双重取负 / 函数 / 聚合 / 常量 / 与 % 组合 / != -0.0
    assert names(keep(MetricCompare(MetricNeg("kills"), "<=", -2))) == ["a", "c"]
    assert names(keep(MetricCompare(MetricNeg(MetricBinary("-", "kills", "steps")), ">=", 2))) == [
        "b"
    ]
    assert names(keep(MetricCompare(MetricNeg(MetricNeg("kills")), "==", 2.5))) == ["c"]
    assert names(keep(MetricCompare(MetricNeg("free"), ">=", -5))) == ["b", "c"]
    assert names(
        keep(
            MetricCompare(
                MetricNeg(MetricCall("abs", MetricBinary("-", "kills", 2.5))), ">=", -1.5
            )
        )
    ) == ["a", "c"]
    assert names(keep(MetricCompare(MetricNeg("kills"), "!=", -0.0))) == ["a", "c"]
    assert names(keep(MetricCompare(MetricBinary("**", MetricNeg("kills"), 3), "==", 0))) == ["b"]
    # 与聚合组合：-kills <= -avg(kills) → kills >= 2.1667 → a / c；kills >= (-min(free) * 2) → 全留
    agg_cmp = MetricCompare(MetricNeg("kills"), "<=", MetricNeg(MetricAggregate("avg", "kills")))
    assert names(keep(agg_cmp)) == ["a", "c"]
    assert keep(MetricCompare("kills", ">=", MetricBinary("*", MetricNeg(MetricAggregate("min", "free")), 2))) == (
        a,
        b,
        c,
    )
    assert keep(MetricCompare(MetricNeg("kills"), ">=", MetricNeg("steps"))) == (b,)
    assert keep(None) == (a, b, c)

    # 9) compute_aggregates 穿过 MetricNeg 的收集顺序与去重
    assert compute_aggregates(agg_cmp, points, metric_getter=_synth_getter) == {
        MetricAggregate("avg", "kills"): 6.5 / 3
    }
    both = MetricCompare(
        MetricNeg(MetricAggregate("max", "kills")), "<=", MetricNeg(MetricAggregate("avg", "kills"))
    )
    aggs = compute_aggregates(both, points, metric_getter=_synth_getter)
    assert list(aggs.keys()) == [MetricAggregate("max", "kills"), MetricAggregate("avg", "kills")]
    assert aggs[MetricAggregate("max", "kills")] == 4.0
    assert aggs[MetricAggregate("avg", "kills")] == 6.5 / 3
    dedup = MetricCompare(
        MetricBinary("+", MetricNeg(MetricAggregate("avg", "kills")), MetricAggregate("avg", "kills")),
        "==",
        0,
    )
    assert list(compute_aggregates(dedup, points, metric_getter=_synth_getter).keys()) == [
        MetricAggregate("avg", "kills")
    ]
    assert keep(dedup) == (a, b, c)
    assert compute_aggregates(cmp_mod, points, metric_getter=_synth_getter) == {}
    assert compute_aggregates(MetricCompare(MetricNeg(MetricBinary("+", "kills", 1)), ">=", MetricNeg(2)), points, metric_getter=_synth_getter) == {}

    # 10) 求值报错：模零 / 0 的负数次幂 / 复数结果 / 溢出 / None / bool / 非数值 / NaN / 未知指标
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("%", "kills", "zero"), ">=", 1)))
        == "算术表达式取模的除数不能为 0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("%", 1, 0), ">=", 0)))
        == "算术表达式取模的除数不能为 0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("%", 1.5, 0.0), ">=", 0)))
        == "算术表达式取模的除数不能为 0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("%", "kills", MetricNeg("kills")), ">=", 0)))
        == "算术表达式取模的除数不能为 0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("**", "zero", -1), ">=", 1)))
        == "算术表达式幂运算中底数 0 不能取负数次幂（指数 -1.0）"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("**", 0, -2), ">=", 1)))
        == "算术表达式幂运算中底数 0 不能取负数次幂（指数 -2.0）"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("**", MetricNeg("kills"), 0.5), ">=", 1)))
        == "算术表达式幂运算的结果不是实数（底数 -4.0，指数 0.5）"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("**", "kills", 1000), ">=", 1)))
        == "算术表达式幂运算溢出（底数 4.0，指数 1000.0）"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricNeg("nil"), "==", 0)))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricNeg("flag"), "==", 0)))
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricNeg("text"), "==", 0)))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricNeg("nan"), "==", 0)))
        == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
    )
    assert _val_err(lambda: keep(MetricCompare(MetricNeg("bogus"), "==", 0))) == "未知指标 'bogus'"
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("%", "bogus", 2), "==", 0)))
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("**", 2, "nil"), ">=", 1)))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("%", "nil", "flag"), "==", 0)))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )

    # 11) 短路：OR 首支已为真时不再求值右侧的 MetricNeg 未知指标；AND 假分支同理
    short = [a]
    kept_one = filter_by_metrics(
        short,
        MetricAny((MetricWhere("kills", "==", 4), MetricCompare(MetricNeg("nope"), ">=", 1))),
        metric_getter=_synth_getter,
    )
    assert names(kept_one) == ["a"]
    assert (
        _val_err(
            lambda: keep(MetricAny((MetricWhere("kills", "==", 4), MetricCompare(MetricNeg("nope"), ">=", 1))))
        )
        == "未知指标 'nope'"
    )
    assert (
        _val_err(
            lambda: keep(
                MetricAny(
                    (
                        MetricCompare(MetricBinary("%", "kills", 2), "==", 0.5),
                        MetricCompare(MetricBinary("**", "nope", 2), ">=", 1),
                    )
                )
            )
        )
        == "未知指标 'nope'"
    )
    assert (
        _val_err(
            lambda: keep(
                MetricAll(
                    (
                        MetricCompare(MetricBinary("%", "kills", 2), "==", 0),
                        MetricCompare(MetricNeg("nope"), ">=", 1),
                    )
                )
            )
        )
        == "未知指标 'nope'"
    )
    assert (
        _val_err(
            lambda: keep(
                MetricAll(
                    (
                        MetricCompare(MetricNeg("kills"), "<=", 0),
                        MetricCompare(MetricNeg("nope"), ">=", 1),
                    )
                )
            )
        )
        == "未知指标 'nope'"
    )

    # 12) 原表不变
    assert names(points) == ["a", "b", "c"]
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]


# ---------------------------------------------------------------------------
# HF：走查 D 4 点 WhatIfResult（lmkd_whatif）
# ---------------------------------------------------------------------------


def test_modpow_filter_on_walkthrough_d_lmkd():
    """走查 HF：走查 D 2×2 网格 —— `%` / `**` / `MetricNeg` 过滤、布尔组合、描述文案与报错、原网格不变。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    # 1) -kills <= -1 → 只剩 P0
    unary = res.filter_grid(MetricCompare(MetricNeg("kills"), "<=", -1))
    assert isinstance(unary, WhatIfResult) and unary is not res
    assert _ids(unary.points) == (id(p0),)
    assert unary.axis_names == res.axis_names
    assert unary.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert unary.values("kills") == [1]
    assert unary.values("first_kill_step") == [2]

    # 2) kills ** 2 == 1 → P0
    squared = res.filter_grid(MetricCompare(MetricBinary("**", "kills", 2), "==", 1))
    assert _ids(squared.points) == (id(p0),)
    assert squared.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert squared.values("kills") == [1]

    # 3) reclaimed_file_kb % 400 == 0 → P2 / P3（600 % 400 = 200）
    modulo = res.filter_grid(MetricCompare(MetricBinary("%", "reclaimed_file_kb", 400), "==", 0))
    assert _ids(modulo.points) == (id(p2), id(p3))
    assert modulo.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert modulo.values("reclaimed_file_kb") == [800, 800]
    assert modulo.values("kills") == [0, 0]

    # 4) backpressure_steps % 2 == 0 → 全留（0 / 0 / 2 / 2）
    all_even = res.filter_grid(
        MetricCompare(MetricBinary("%", "backpressure_steps", 2), "==", 0)
    )
    assert _ids(all_even.points) == (id(p0), id(p1), id(p2), id(p3))
    assert all_even.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert all_even.values("backpressure_steps") == [0, 0, 2, 2]

    # 5) -(reclaimed_file_kb - 800) >= 200 → reclaimed <= 600 → P0 / P1
    negated = res.filter_grid(
        MetricCompare(
            MetricNeg(MetricBinary("-", "reclaimed_file_kb", 800)), ">=", 200
        )
    )
    assert _ids(negated.points) == (id(p0), id(p1))
    assert negated.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert negated.values("reclaimed_file_kb") == [600, 600]
    assert negated.values("kills") == [1, 0]

    # 6) all(kills >= 1, -backpressure_steps <= 0) → P0
    both = res.filter_grid(
        {
            "all": [
                MetricCompare("kills", ">=", 1),
                MetricCompare(MetricNeg("backpressure_steps"), "<=", 0),
            ]
        }
    )
    assert _ids(both.points) == (id(p0),)
    assert both.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert both.values("kills") == [1]

    # 7) any(kills ** 2 == 1, reclaimed_file_kb % 400 == 0) → P0 / P2 / P3
    either = res.filter_grid(
        {
            "any": [
                MetricCompare(MetricBinary("**", "kills", 2), "==", 1),
                MetricCompare(MetricBinary("%", "reclaimed_file_kb", 400), "==", 0),
            ]
        }
    )
    assert _ids(either.points) == (id(p0), id(p2), id(p3))
    assert either.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert either.values("reclaimed_file_kb") == [600, 800, 800]

    # 8) 四种写法等价：直接节点 / {"all": [...]} / 单元素序列 / 双重取反
    node = MetricCompare(MetricBinary("**", "kills", 2), "==", 1)
    for where in (node, {"all": [node]}, [node], MetricNot(MetricNot(node))):
        other = res.filter_grid(where)
        assert other is not res and other is not squared
        assert _ids(other.points) == (id(p0),)
        assert other.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        assert other.values("kills") == [1]

    # 9) 空结果文案带 `%` / `**` / `MetricNeg` 描述
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricBinary("**", "kills", 2), ">", 9)))
        == "按指标条件 (kills ** 2) > 9 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricNeg("kills"), ">", 0)))
        == "按指标条件 -kills > 0 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricBinary("%", "reclaimed_file_kb", 400), "==", 1)
            )
        )
        == "按指标条件 (reclaimed_file_kb % 400) == 1 过滤后没有任何点（当前网格共 4 个点）"
    )
    # 10) None 派生指标：first_kill_step 包进 MetricNeg → P1 处 None 报错
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricNeg("first_kill_step"), "<=", 0)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 11) 未知指标
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricBinary("%", "nope", 2), "==", 0)))
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    # 12) 旧写法（MetricWhere 三元组）照旧 → P0
    legacy = res.filter_grid(("kills", ">=", 1))
    assert _ids(legacy.points) == (id(p0),)
    assert legacy.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    # 13) 空条件
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 14) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("first_kill_step") == [2, None, None, None]


# ---------------------------------------------------------------------------
# HG：走查 O 6 点 + 走查 P 6 点 MemcgWhatIfResult（memcg_whatif）
# ---------------------------------------------------------------------------


def test_modpow_filter_on_walkthrough_o_and_p_memcg():
    """走查 HG：走查 O（bg.high × zram）与走查 P（app.max × compress_ratio）的取模 / 幂 / 一元负号过滤。"""
    res = _walk_o_grid()
    assert len(res) == 6
    assert res.axis_names == (BG_HIGH, ZRAM)
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = res.points

    # 1) throttled_steps % 2 == 0 → O0 (0) / O1 (0) / O4 (2) / O5 (0)
    even = res.filter_grid(
        MetricCompare(MetricBinary("%", "group.bg.throttled_steps", 2), "==", 0)
    )
    assert isinstance(even, MemcgWhatIfResult) and even is not res
    assert _ids(even.points) == (id(o0), id(o1), id(o4), id(o5))
    assert even.axis_names == res.axis_names
    assert even.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert even.values("group.bg.throttled_steps") == [0, 0, 2, 0]

    # 2) -throttled_steps <= -2 → throttled >= 2 → O2 (3) / O4 (2)
    throttled = res.filter_grid(
        MetricCompare(MetricNeg("group.bg.throttled_steps"), "<=", -2)
    )
    assert _ids(throttled.points) == (id(o2), id(o4))
    assert throttled.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert throttled.values("group.bg.throttled_steps") == [3, 2]
    assert throttled.values("group.bg.swapped_kb") == [0, 0]

    # 3) throttled_steps ** 2 >= 4 → O2 (9) / O4 (4)
    squared = res.filter_grid(
        MetricCompare(MetricBinary("**", "group.bg.throttled_steps", 2), ">=", 4)
    )
    assert _ids(squared.points) == (id(o2), id(o4))
    assert squared.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert squared.values("group.bg.throttled_steps") == [3, 2]

    # 4) swapped_kb ** 0.5 >= 30 → 只剩 O3（900 开方 = 30；600 开方 ≈ 24.49）
    rooted = res.filter_grid(
        MetricCompare(MetricBinary("**", "group.bg.swapped_kb", 0.5), ">=", 30)
    )
    assert _ids(rooted.points) == (id(o3),)
    assert rooted.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    assert rooted.values("group.bg.swapped_kb") == [900]

    # 5) -(free_kb - 3000) >= 300 → free <= 2700 → O0 / O1
    low_free = res.filter_grid(
        MetricCompare(MetricNeg(MetricBinary("-", "free_kb", 3_000)), ">=", 300)
    )
    assert _ids(low_free.points) == (id(o0), id(o1))
    assert low_free.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
    assert low_free.values("free_kb") == [2_700, 2_700]

    # 6) 空结果文案：算术描述里带点号的指标名原样输出
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricBinary("**", "group.bg.throttled_steps", 2), ">", 99)
            )
        )
        == "按指标条件 (group.bg.throttled_steps ** 2) > 99 过滤后没有任何点（当前网格共 6 个点）"
    )
    # 7) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricBinary("%", "bogus", 2), "==", 0)))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 6
    assert _ids(res.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    assert res.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # ---- 走查 P ----
    res_p = _walk_p_grid()
    assert len(res_p) == 6
    assert res_p.axis_names == (APP_MAX, CR)
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert res_p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = res_p.points

    # 8) free_kb % 2 == 0 → P0 (3 250) / P2 (3 450) / P4 (3 250)
    even_free = res_p.filter_grid(MetricCompare(MetricBinary("%", "free_kb", 2), "==", 0))
    assert isinstance(even_free, MemcgWhatIfResult) and even_free is not res_p
    assert _ids(even_free.points) == (id(p0), id(p2), id(p4))
    assert even_free.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0,)}
    assert even_free.values("free_kb") == [3_250, 3_450, 3_250]

    # 9) -free_kb >= -3300 → free <= 3300 → P0 / P4
    capped = res_p.filter_grid(MetricCompare(MetricNeg("free_kb"), ">=", -3_300))
    assert _ids(capped.points) == (id(p0), id(p4))
    assert capped.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert capped.values("free_kb") == [3_250, 3_250]
    assert capped.values("oom_kills_total") == [0, 0]

    # 10) oom_kills_total ** 2 == 1 与 oom_kills_total % 2 == 1 都 → P2 / P3
    powered = res_p.filter_grid(
        MetricCompare(MetricBinary("**", "oom_kills_total", 2), "==", 1)
    )
    assert _ids(powered.points) == (id(p2), id(p3))
    assert powered.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert powered.values("first_oom_kill_step") == [3, 3]
    odd = res_p.filter_grid(MetricCompare(MetricBinary("%", "oom_kills_total", 2), "==", 1))
    assert _ids(odd.points) == (id(p2), id(p3))
    assert odd.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert odd.values("oom_kills_total") == [1, 1]

    # 11) 序列：[oom_kills_total >= 1, free_kb % 50 == 0] → 只剩 P2 (3 450)
    seq = res_p.filter_grid(
        [
            MetricCompare("oom_kills_total", ">=", 1),
            MetricCompare(MetricBinary("%", "free_kb", 50), "==", 0),
        ]
    )
    assert _ids(seq.points) == (id(p2),)
    assert seq.axis_values == {APP_MAX: (1_300,), CR: (2.0,)}
    assert seq.values("free_kb") == [3_450]

    # 12) None 派生指标 first_oom_kill_step 包进 MetricNeg → P0 处 None 报错
    assert (
        _val_err(lambda: res_p.filter_grid(MetricCompare(MetricNeg("first_oom_kill_step"), ">=", -3)))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 13) 空结果文案
    assert (
        _val_err(lambda: res_p.filter_grid(MetricCompare("oom_kills_total", ">", 9)))
        == "按指标条件 oom_kills_total > 9 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(lambda: res_p.filter_grid(MetricCompare(MetricBinary("**", "oom_kills_total", 2), ">", 9)))
        == "按指标条件 (oom_kills_total ** 2) > 9 过滤后没有任何点（当前网格共 6 个点）"
    )
    # 14) 原网格不变
    assert len(res_p) == 6
    assert _ids(res_p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert res_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]


# ---------------------------------------------------------------------------
# HH：走查 G 4 行 + 走查 Q 12 行代价-收益报告
# ---------------------------------------------------------------------------


def test_modpow_filter_on_cost_benefit_reports():
    """走查 HH：走查 G 4 行 CostBenefitReport 与走查 Q 12 行 MemcgCostBenefitReport 的 `%` / `**` / `MetricNeg` 过滤。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) peak_some % 3 == 0 → C (30) / D (33)
    divisible = cb.filter_grid(MetricCompare(MetricBinary("%", "peak_some", 3), "==", 0))
    assert isinstance(divisible, CostBenefitReport) and divisible is not cb
    assert _ids(divisible.rows) == (id(r2), id(r3))
    assert _ids(divisible.grid.points) == (id(g2), id(g3))
    assert divisible.some_thresholds == (20.0,)
    assert divisible.swap_cost_some_per_mb == (0.0, 2.56)
    assert divisible.grid.axis_values == {SOME: (20.0,), SWAP_COST_CB: (0.0, 2.56)}
    assert [r.peak_some for r in divisible.rows] == [30.0, 33.0]

    # 2) -(peak_some - 20) >= -11 → peak <= 31 → A (23) / B (26) / C (30)
    shaded = cb.filter_grid(
        MetricCompare(MetricNeg(MetricBinary("-", "peak_some", 20)), ">=", -11)
    )
    assert _ids(shaded.rows) == (id(r0), id(r1), id(r2))
    assert _ids(shaded.grid.points) == (id(g0), id(g1), id(g2))
    assert shaded.some_thresholds == (6.0, 20.0)
    assert shaded.swap_cost_some_per_mb == (0.0, 2.56)
    assert shaded.grid.axis_values == {SOME: (6.0, 20.0), SWAP_COST_CB: (0.0, 2.56)}
    assert [r.peak_some for r in shaded.rows] == [23.0, 26.0, 30.0]

    # 3) backpressure_steps ** 2 == 4 → A / B（steps 2 → 4；C / D steps 1 → 1）
    squared = cb.filter_grid(
        MetricCompare(MetricBinary("**", "backpressure_steps", 2), "==", 4)
    )
    assert _ids(squared.rows) == (id(r0), id(r1))
    assert _ids(squared.grid.points) == (id(g0), id(g1))
    assert squared.some_thresholds == (6.0,)
    assert squared.swap_cost_some_per_mb == (0.0, 2.56)
    assert squared.grid.axis_values == {SOME: (6.0,), SWAP_COST_CB: (0.0, 2.56)}
    assert [r.backpressure_steps for r in squared.rows] == [2, 2]
    assert [r.backpressure_compress_ms for r in squared.rows] == [4.0, 4.0]

    # 4) any(backpressure_steps <= 1, -peak_some == -30) → C / D；not(backpressure_steps ** 2 == 4) → C / D
    either = cb.filter_grid(
        {
            "any": [
                MetricCompare("backpressure_steps", "<=", 1),
                MetricCompare(MetricNeg("peak_some"), "==", -30),
            ]
        }
    )
    assert _ids(either.rows) == (id(r2), id(r3))
    assert _ids(either.grid.points) == (id(g2), id(g3))
    assert either.some_thresholds == (20.0,)
    assert either.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in either.rows] == [1, 1]
    negated = cb.filter_grid(
        {"not": MetricCompare(MetricBinary("**", "backpressure_steps", 2), "==", 4)}
    )
    assert _ids(negated.rows) == (id(r2), id(r3))
    assert _ids(negated.grid.points) == (id(g2), id(g3))
    assert negated.some_thresholds == (20.0,)
    assert [r.peak_some for r in negated.rows] == [30.0, 33.0]

    # 5) 空结果文案：MetricNeg 描述（右侧 -1）
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(MetricNeg("peak_some"), ">", -1)))
        == "按指标条件 -peak_some > -1 过滤后没有任何行（当前报告共 4 行）"
    )
    # 6) 非数值快照字段 / 未知指标 / 旧写法
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(MetricNeg("zram_compress_order"), ">=", 1)))
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(MetricBinary("%", "bogus", 2), "==", 0)))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    legacy = cb.filter_grid(("compress_ms", "==", 6.0))
    assert _ids(legacy.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _val_err(lambda: cb.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 7) 原报告不变
    assert len(cb) == 4
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert _ids(cb.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))

    # ---- 走查 Q ----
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
    R = mq.rows
    GP = mq.grid.points

    # 8) compress_ms % 2 == 1 → 只剩行 11（3.0 % 2 = 1.0；行 7 的 4.5 % 2 = 0.5）
    odd_ms = mq.filter_grid(MetricCompare(MetricBinary("%", "compress_ms", 2), "==", 1))
    assert isinstance(odd_ms, MemcgCostBenefitReport) and odd_ms is not mq
    assert _ids(odd_ms.rows) == (id(R[11]),)
    assert _ids(odd_ms.grid.points) == (id(GP[11]),)
    assert odd_ms.high_kb == (1_600,)
    assert odd_ms.zram_limit_kb == (1_000,)
    assert odd_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in odd_ms.rows] == [3.0]

    # 9) compress_ms ** 2 >= 9 → 行 7 (20.25) / 行 11 (9.0)
    squared_ms = mq.filter_grid(
        MetricCompare(MetricBinary("**", "compress_ms", 2), ">=", 9)
    )
    assert _ids(squared_ms.rows) == (id(R[7]), id(R[11]))
    assert _ids(squared_ms.grid.points) == (id(GP[7]), id(GP[11]))
    assert squared_ms.high_kb == (1_000, 1_600)
    assert squared_ms.zram_limit_kb == (1_000,)
    assert squared_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in squared_ms.rows] == [4.5, 3.0]

    # 10) -(compress_ms - 6) <= 1.5 → compress >= 4.5 → 行 7
    unary_ms = mq.filter_grid(
        MetricCompare(MetricNeg(MetricBinary("-", "compress_ms", 6)), "<=", 1.5)
    )
    assert _ids(unary_ms.rows) == (id(R[7]),)
    assert _ids(unary_ms.grid.points) == (id(GP[7]),)
    assert unary_ms.high_kb == (1_000,)
    assert unary_ms.zram_limit_kb == (1_000,)
    assert unary_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in unary_ms.rows] == [4.5]

    # 11) -total_reclaimed_kb <= -800 → total >= 800 → 行 6 / 7 / 10 / 11
    reclaimed = mq.filter_grid(
        MetricCompare(MetricNeg("total_reclaimed_kb"), "<=", -800)
    )
    assert _ids(reclaimed.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(reclaimed.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert reclaimed.high_kb == (1_000, 1_600)
    assert reclaimed.zram_limit_kb == (1_000,)
    assert reclaimed.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in reclaimed.rows] == [1_100, 1_100, 800, 800]

    # 12) compress_ms % 1.5 == 0 → 全 12 行（0.0 / 4.5 / 3.0 都能整除 1.5）
    all_rows = mq.filter_grid(MetricCompare(MetricBinary("%", "compress_ms", 1.5), "==", 0))
    assert _ids(all_rows.rows) == tuple(id(R[i]) for i in range(12))
    assert _ids(all_rows.grid.points) == tuple(id(GP[i]) for i in range(12))
    assert all_rows.high_kb == (0, 1_000, 1_600)
    assert all_rows.zram_limit_kb == (0, 1_000)
    assert all_rows.compress_ms_per_mb == (0.0, 5.12)

    # 13) 空结果文案（`compress_ms ** 2 > 99`）
    assert (
        _val_err(
            lambda: mq.filter_grid(MetricCompare(MetricBinary("**", "compress_ms", 2), ">", 99))
        )
        == "按指标条件 (compress_ms ** 2) > 99 过滤后没有任何行（当前报告共 12 行）"
    )
    # 14) 未知指标 / 空条件 / 原报告不变
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare(MetricBinary("%", "group.bg.high_kb", 2), "==", 0)))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert _val_err(lambda: mq.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(mq) == 12
    assert _ids(mq.rows) == tuple(id(R[i]) for i in range(12))
    assert _ids(mq.grid.points) == tuple(id(GP[i]) for i in range(12))
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


# ---------------------------------------------------------------------------
# HI：整机联动 what-if CP 2×2 + 代价-收益报告 DI 3 行
# ---------------------------------------------------------------------------


def test_modpow_filter_on_global_whatif_and_report():
    """走查 HI：整机联动 CP 2×2 网格与 DI 3 行报告 —— `%` / `**` / `MetricNeg` / criteria 叠加 / 链式 / 报错 / 原对象不变。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills % 2 == 0 → 前两点 (800, 0) / (800, 1000)
    even_kills = res.filter_grid(MetricCompare(MetricBinary("%", "lmkd_kills", 2), "==", 0))
    assert isinstance(even_kills, MemcgGlobalWhatIfResult) and even_kills is not res
    assert _ids(even_kills.points) == (id(pts[0]), id(pts[1]))
    assert even_kills.axis_names == res.axis_names
    assert even_kills.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert _cp_params(even_kills) == [(800, 0), (800, 1000)]
    assert even_kills.values("lmkd_kills") == [2, 2]
    assert even_kills.values("lmkd_blocked_steps") == [0, 2]

    # 2) -lmkd_blocked_steps <= -3 → blocked >= 3 → 后两点 (850, 0) / (850, 1000)
    blocked = res.filter_grid(MetricCompare(MetricNeg("lmkd_blocked_steps"), "<=", -3))
    assert _ids(blocked.points) == (id(pts[2]), id(pts[3]))
    assert blocked.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(blocked) == [(850, 0), (850, 1000)]
    assert blocked.values("lmkd_blocked_steps") == [3, 3]
    assert blocked.values("lmkd_kills") == [1, 1]

    # 3) lmkd_kills ** 2 >= 4 → 前两点（2 → 4 >= 4；1 → 1 < 4）
    squared_kills = res.filter_grid(
        MetricCompare(MetricBinary("**", "lmkd_kills", 2), ">=", 4)
    )
    assert _ids(squared_kills.points) == (id(pts[0]), id(pts[1]))
    assert squared_kills.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert squared_kills.values("lmkd_kills") == [2, 2]

    # 4) 与 criteria 叠加：先按 TIMEOUT=1000 切片，再 lmkd_kills % 2 == 0 → 只剩 (800, 1000)
    sliced = res.filter_grid(
        MetricCompare(MetricBinary("%", "lmkd_kills", 2), "==", 0), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced.points) == (id(pts[1]),)
    assert sliced.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert _cp_params(sliced) == [(800, 1000)]
    assert sliced.values("lmkd_kills") == [2]
    assert sliced.values("lmkd_blocked_steps") == [2]

    # 5) -(lmkd_kills * 2) >= -3 → kills <= 1.5 → 后两点
    scaled = res.filter_grid(
        MetricCompare(MetricNeg(MetricBinary("*", "lmkd_kills", 2)), ">=", -3)
    )
    assert _ids(scaled.points) == (id(pts[2]), id(pts[3]))
    assert scaled.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert scaled.values("lmkd_kills") == [1, 1]

    # 6) 只给轴条件 + MetricNeg where：min_adj=850 且 -lmkd_kills == -1 → 后两点
    neg_only = res.filter_grid(
        MetricCompare(MetricNeg("lmkd_kills"), "==", -1), criteria={MIN_ADJ: 850}
    )
    assert _ids(neg_only.points) == (id(pts[2]), id(pts[3]))
    assert neg_only.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(neg_only) == [(850, 0), (850, 1000)]
    assert neg_only.values("lmkd_kills") == [1, 1]
    only_criteria = res.filter_grid(None, criteria={MIN_ADJ: 850})
    assert _ids(only_criteria.points) == (id(pts[2]), id(pts[3]))
    assert only_criteria.values("lmkd_kills") == [1, 1]
    # 7) 两者都没给报旧文案
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )

    # 8) 空结果文案（整机 what-if 用「当前子网格共 N 个点」）
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare(MetricBinary("**", "lmkd_kills", 2), ">", 99))
        )
        == "按指标条件 (lmkd_kills ** 2) > 99 过滤后没有任何点（当前子网格共 4 个点）"
    )
    # 9) None 派生指标 first_under_min_step 包进 MetricNeg → (800, 0) 处 None 报错
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricNeg("first_under_min_step"), "<=", -1)))
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )
    # 10) 未知指标
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricBinary("%", "no_such_metric", 2), "==", 0)))
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    # 11) 原网格不变
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1_000), (850, 0), (850, 1_000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _di_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    R = rep.rows
    GP = rep.grid.points

    # 12) lmkd_kills % 2 == 0 → 行 0 / 行 1
    even_rows = rep.filter_grid(MetricCompare(MetricBinary("%", "lmkd_kills", 2), "==", 0))
    assert isinstance(even_rows, MemcgGlobalCostBenefitReport) and even_rows is not rep
    assert len(even_rows) == 2
    assert _ids(even_rows.rows) == (id(R[0]), id(R[1]))
    assert _ids(even_rows.grid.points) == (id(GP[0]), id(GP[1]))
    assert even_rows.lmkd_kill_timeout_ms == (0, 1_000)
    assert even_rows.low_kb == (500,)
    assert even_rows.protect_low == (True,)
    assert even_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1_000)}
    assert [r.lmkd_kills for r in even_rows.rows] == [2, 2]
    assert [r.lmkd_blocked_steps for r in even_rows.rows] == [0, 2]

    # 13) -lmkd_blocked_steps <= -3 → 只剩行 2
    blocked_rows = rep.filter_grid(MetricCompare(MetricNeg("lmkd_blocked_steps"), "<=", -3))
    assert len(blocked_rows) == 1
    assert _ids(blocked_rows.rows) == (id(R[2]),)
    assert _ids(blocked_rows.grid.points) == (id(GP[2]),)
    assert blocked_rows.lmkd_kill_timeout_ms == (2_000,)
    assert blocked_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert [r.lmkd_blocked_steps for r in blocked_rows.rows] == [3]

    # 14) lmkd_blocked_steps ** 2 >= 4 → 行 1 (4) / 行 2 (9)；再链式 not(lmkd_kills >= 2) → 只剩行 2
    powered = rep.filter_grid(
        MetricCompare(MetricBinary("**", "lmkd_blocked_steps", 2), ">=", 4)
    )
    assert len(powered) == 2
    assert _ids(powered.rows) == (id(R[1]), id(R[2]))
    assert _ids(powered.grid.points) == (id(GP[1]), id(GP[2]))
    assert powered.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert powered.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000, 2_000)}
    assert [r.lmkd_blocked_steps for r in powered.rows] == [2, 3]
    chained = powered.filter_grid(MetricNot(MetricCompare("lmkd_kills", ">=", 2)))
    assert chained is not powered
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[2]),)
    assert _ids(chained.grid.points) == (id(GP[2]),)
    assert chained.lmkd_kill_timeout_ms == (2_000,)
    assert chained.low_kb == (500,) and chained.protect_low == (True,)
    assert chained.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert chained.grid.values("lmkd_kills") == [1]
    assert chained.grid.values("lmkd_blocked_steps") == [3]

    # 15) 空结果文案（原报告 3 行 / 子报告 1 行）：-lmkd_kills > -0.5 ⇔ kills < 0.5，无行命中
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricNeg("lmkd_kills"), ">", -0.5)))
        == "按指标条件 -lmkd_kills > -0.5 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(lambda: chained.filter_grid(MetricCompare(MetricNeg("lmkd_kills"), ">", -0.5)))
        == "按指标条件 -lmkd_kills > -0.5 过滤后没有任何行（当前子报告共 1 行）"
    )
    assert (
        _val_err(lambda: chained.filter_grid(MetricCompare("lmkd_kills", ">", 9)))
        == "按指标条件 lmkd_kills > 9 过滤后没有任何行（当前子报告共 1 行）"
    )

    # 16) 报错：未知指标 / 不在行摘要的 first_under_min_step / 空条件
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricBinary("%", "bogus", 2), "==", 0)))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricNeg("first_under_min_step"), ">=", 0)))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(lambda: rep.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )

    # 17) 原报告不变
    assert len(rep) == 3
    assert _ids(rep.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
