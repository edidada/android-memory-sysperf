"""过滤表达式的跨点聚合子表达式（`MetricAggregate`）自测（7.49；knowledge/04 第 4.34 节）。

7.47 给 `filter_grid` 的过滤表达式加了算术子表达式（`MetricBinary` 的 `+ - * /`）与跨指标比较（`MetricCompare`），
7.48 给算术操作数加了标量函数（`MetricCall` 的 `abs / round / floor / ceil / sqrt / min / max / clamp`），但仍写不出
「只看高于均值的点」「回收量达到全体最大值 9 成的点」「压缩耗时超过平均的行」这类**跨点聚合**条件——只能自己先
`values()` 求均值再填字面量。7.49 在 `memcg_global_filter` 新增 `FILTER_AGG_FUNCS` 与 frozen 节点
`MetricAggregate(name, metric)`（`min / max / sum / avg / count`，可嵌进 `MetricBinary` / `MetricCall` / `MetricCompare`），
`compute_aggregates(expr, points, *, metric_getter)` / `_aggregate_value` 在候选点集上把表达式里每个不同的聚合节点
只求值一次，`aggregates` 经 `filter_by_metrics` → `_eval_node` → `_compare_matches` → `_arith_value` / `_call_value`
逐层透传；六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得跨点聚合（都经 `normalize_filter` /
`check_filter_expr` + `filter_by_metrics`），六个模块同样导出 `MetricAggregate` 同一对象；`MetricWhere` / 语法糖 /
`MetricBinary` / `MetricCall` / `MetricCompare` / `FILTER_FUNC_ARITY` / `FILTER_ARITH_OPS` / `FILTER_OPS` /
`normalize_where` 平铺契约与 7.47 / 7.48 的全部报错文案保持原样。

走查 GZ ~ HD：
- GZ 纯层：`FILTER_AGG_FUNCS` 与六个模块的同一对象导出；`MetricAggregate(name, metric)` 的构造 / 字段 / eq / hash /
  repr 与嵌套；全部构造报错文案（未知聚合函数含非 str / 区分大小写、指标名非空字符串，先函数名后指标名）；实参位置
  沿用 7.47 的 `_check_arith_operand` 文案；`normalize_filter` / `check_filter_expr` 对 `MetricCompare(…, MetricAggregate, …)`
  原样返回、放进 `all / any / not` 与序列的归一 / 幂等 / 展平 / 双重取反，`MetricAggregate` 直接或嵌 `all / not` / 序列被拒
  （`聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）、旧 `MetricCall` / `MetricBinary` 文案与
  `normalize_where` 拒绝 `MetricCompare` 不变；`describe_filter` 的十条聚合 / 嵌套 / 组合描述；`compute_aggregates`
  的取值（`avg(kills) == 6.5 / 3`、`sum / min / max / count`、去重、顺序、空表达式 `{}`、空候选集 `count → 0.0` /
  `avg → 没有任何数值（共 0 个点）`、`None` 跳过）、报错（`nil` 全 None → 没有任何数值、`flag` bool、`text` 非数值、
  `nan` NaN、`bogus` 未知指标）与无上下文 `_arith_value` / `_compare_matches` 报「需要在候选点集上求值」；
  `filter_by_metrics` 的十二种聚合过滤结果（`kills > avg(kills)` → a / c、`kills - avg(kills) >= 1` → a、
  `kills * 2 >= sum(kills)` → a、`steps >= avg(steps)` → b、`free >= avg(free)` → a、`free < avg(free)` → b / c、
  `round(avg(steps)) == 3` → 全留、`abs(kills - avg(kills)) >= 1` → a / b、`clamp(kills, 0, floor(avg(kills))) == 2` → a / c、
  `count(text) == 3` / `count(nil) == 0` → 全留、`all / any` 组合）、空结果 `()`、聚合先于逐点过滤报错、
  `any(…)` 短路也不跳过聚合预求值；原表 3 点不变；
- HA 走查 D 2×2 `lmkd_whatif.WhatIfResult.filter_grid`：`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、
  `backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`——`reclaimed_file_kb >= avg` → P2 / P3、
  `< avg` → P0 / P1、`kills > avg` → P0、`kills == max` → P0、`kills == min` → P1 / P2 / P3、
  `backpressure_steps <= avg` → P0 / P1、`abs(kills - bp) >= avg(bp)` → P0 / P2 / P3、`all + any` 组合、
  `kills >= avg(kills) * 2` → P0、`count(kills) == 4` / `count(first_kill_step) == 1` / `avg(first_kill_step) == 2` → 全留、
  `sqrt(avg(kills)) >= 0.5`、`round(avg(reclaimed_file_kb) / 100) == 7` → 全留、四种写法等价、空结果文案、
  `first_kill_step` None 报错、未知指标（左右两侧）、聚合节点直接当条件被拒、旧写法与原网格不变；
- HB 走查 O 6 点与走查 P 6 点 `memcg_whatif.MemcgWhatIfResult.filter_grid`：`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、
  `group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]` 与
  `oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、
  `free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`——O `throttled > avg` → O2 / O4、`throttled <= avg` → O0 / O1 / O3 / O5、
  `swapped >= avg` → O3 / O5、`swapped == max` → O3、`free_kb > avg` → O3 / O5、`free_kb <= avg` → O0 / O1 / O2 / O4、
  `free_kb <= min` → O0 / O1、`all + any`、`throttled < min + 1` → O0 / O1 / O5、`round(avg(free_kb) / 100) == 30` → 全留、
  `count(swapped) == 6` → 全留；P `oom_kills_total > avg` → P2 / P3、`free_kb > avg` → P1 / P2 / P3 / P5、
  `free_kb >= max - 25` → P2 / P3、`free_kb < min + 100` → P0 / P4、`oom_kills_total >= max` → P2 / P3、
  `count(first_oom_kill_step) == 2` / `avg(first_oom_kill_step) == 3` → 全留、`round(avg(free_kb)) == 3362` → 全留（银行家舍入
  3 362.5 → 3 362）；空结果、`first_oom_kill_step` None、未知指标、直接当条件被拒、原网格不变；
- HC 走查 G 4 行 `cost_benefit.CostBenefitReport.filter_grid`（`peak_some [23.0, 26.0, 30.0, 33.0]`、
  `backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`、`compress_ms` 全 6.0）与走查 Q 12 行
  `memcg_cost_benefit.MemcgCostBenefitReport.filter_grid`（`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200,
  800, 800]`、`compress_ms` 仅 R7 = 4.5 / R11 = 3.0 其余 0.0）——G `peak_some > avg` → C / D、`<= avg` → A / B、
  `backpressure_steps >= avg` → A / B、`backpressure_steps <= min` → C / D、`compress_ms == avg(compress_ms)` → 全留、
  `abs(peak_some - avg(peak_some)) >= 5` → A / D、`round(avg(peak_some)) == 28` → 全留、`count(peak_some) == 4` → 全留、
  `min(peak_some) >= 23` → 全留、空结果 `compress_ms > avg(compress_ms)`；Q `total > avg` → R6 / R7 / R10 / R11、
  `total == min` → R0 ~ R3、`compress_ms > avg` → R7 / R11、`compress_ms == max` → R7、`total >= max - 100` → R6 / R7、
  `any(total == max, compress_ms == max)` → R6 / R7、`abs(compress_ms - avg(compress_ms)) >= 2` → R7 / R11、
  `round(avg(total)) == 383` → 全留、`count(compress_ms) == 12` → 全留、空结果 `compress_ms > max(compress_ms)` 与
  `total >= avg(total) * 3`；未知指标、直接当条件被拒、旧写法与原报告不变；
- HD 整机联动两层：what-if `CP` 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、
  `first_under_min_step [None, 1, 1, 1]`——`lmkd_kills > avg` → (800, 0) / (800, 1 000)、`<= avg` → (850, 0) / (850, 1 000)、
  `blocked > avg` → (850, 0) / (850, 1 000)、`blocked >= avg` → (800, 1 000) / (850, 0) / (850, 1 000)、
  `kills >= max` → (800, 0) / (800, 1 000)、`all + not` 组合、`first_under_min_step` 聚合跳过 None（`count == 3` /
  `avg == 1` → 全留）但比较 None 点报错、`criteria={TIMEOUT: 1000}` 上聚合基准是收窄后的 2 点子集（blocked 2 / 3，
  avg 2.5：`>= avg` 与 `> avg` 都只剩 (850, 1 000)，无 criteria 时 `>= avg` 是 3 点）与 `criteria={TIMEOUT: 0}` 子集
  （blocked 0 / 3，avg 1.5 → `>= avg` 只剩 (850, 0)）、空结果（4 点 / 2 点子集）、未知指标、直接当条件被拒、只给轴条件、原网格不变）与代价-收益报告 DI 3 行
  （`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`——`lmkd_kills > avg` →
  R0 / R1、`blocked > avg` → R1 / R2、`blocked >= avg` → R1 / R2、`kill_timeout >= max` → R2、
  `all(kills >= avg(kills), blocked <= avg(blocked))` → R0、`count(blocked) == 3` → 全留、空结果、子报告聚合重算：
  行 1 / 行 2 子报告上 `blocked >= avg(blocked)` → 行 2；单行子报告上 `blocked > avg(blocked)` → 空结果；
  未知指标、直接当条件被拒、原报告不变）。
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
    FILTER_AGG_FUNCS,
    FILTER_ARITH_OPS,
    FILTER_FUNC_ARITY,
    FILTER_FUNC_NAMES,
    FILTER_GRID_NO_CONDITIONS,
    FILTER_OPS,
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCall,
    MetricCompare,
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

UNSUPPORTED_COMPARE = (
    "指标条件 MetricCompare(left='kills', op='>=', right=2) 不支持（支持 MetricWhere(metric, op, value)、"
    "三元组 (metric, op, value) 或 {\"metric\", \"op\", \"value\"} 映射）"
)

AGG_OPTIONS = "'min', 'max', 'sum', 'avg', 'count', 'median', 'p90', 'std', 'p50', 'p95', 'std_s'"
OPERAND_TAIL = "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 "
NO_CONTEXT = "（请通过 filter_by_metrics / compute_aggregates 使用）"
AVG_KILLS = 6.5 / 3
AVG_FREE = 18.0 / 3
AVG_STEPS = 9.0 / 3


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(items) -> tuple:
    return tuple(id(x) for x in items)


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_arith / test_filter_func 同口径）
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


# ---- 整机联动两层（7.29 走查 CI 底座，与 test_filter_arith / test_filter_func 同口径） ----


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
# GZ：纯层（MetricAggregate 构造 / 聚合求值 / 归一 / 描述 / 过滤）
# ---------------------------------------------------------------------------


def _agg_points():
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


def test_agg_filter_pure_layer():
    """走查 GZ：跨点聚合节点 MetricAggregate 的构造、聚合求值、归一、描述与过滤纯层行为。"""
    # 1) 常量与六个模块导出同一对象
    assert FILTER_AGG_FUNCS == (
        "min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s",
    )
    assert FILTER_FUNC_NAMES == ("abs", "round", "floor", "ceil", "sqrt", "min", "max", "clamp")
    assert FILTER_FUNC_ARITY["clamp"] == 3
    assert FILTER_ARITH_OPS == ("+", "-", "*", "/", "//", "%", "**")
    assert FILTER_OPS == ("==", "!=", "<", "<=", ">", ">=")
    assert mgf.FILTER_AGG_FUNCS is FILTER_AGG_FUNCS
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        assert mod.MetricAggregate is MetricAggregate
        assert mod.MetricCall is MetricCall
        assert mod.MetricBinary is MetricBinary
        assert mod.MetricCompare is MetricCompare
        assert mod.MetricWhere is MetricWhere
    assert mgf.MetricAggregate is MetricAggregate

    # 2) 节点构造 / 字段 / eq / hash / repr / 嵌套
    avg_kills = MetricAggregate("avg", "kills")
    assert (avg_kills.name, avg_kills.metric) == ("avg", "kills")
    assert MetricAggregate("avg", "kills") == avg_kills
    assert hash(MetricAggregate("avg", "kills")) == hash(avg_kills)
    assert avg_kills != MetricAggregate("avg", "steps")
    assert avg_kills != MetricAggregate("sum", "kills")
    assert len({MetricAggregate("avg", "kills"), MetricAggregate("avg", "kills"), MetricAggregate("max", "kills")}) == 2
    assert repr(avg_kills) == "MetricAggregate(name='avg', metric='kills')"
    for name in ("min", "max", "sum", "avg", "count"):
        node = MetricAggregate(name, "kills")
        assert (node.name, node.metric) == (name, "kills")
    # 嵌套进 MetricBinary / MetricCall / MetricCompare
    diff = MetricBinary("-", "kills", MetricAggregate("avg", "kills"))
    assert diff.left == "kills" and diff.right == MetricAggregate("avg", "kills")
    assert MetricBinary("*", MetricAggregate("avg", "kills"), 2).left == MetricAggregate("avg", "kills")
    call = MetricCall("clamp", "kills", 0, MetricAggregate("avg", "steps"))
    assert call.args == ("kills", 0, MetricAggregate("avg", "steps"))
    assert MetricCall("floor", MetricAggregate("avg", "kills")).args == (MetricAggregate("avg", "kills"),)
    cmp_node = MetricCompare(MetricAggregate("max", "kills"), ">=", MetricAggregate("avg", "kills"))
    assert cmp_node.left == MetricAggregate("max", "kills")
    assert cmp_node.right == MetricAggregate("avg", "kills")
    inner = MetricAggregate("sum", "free")
    assert MetricBinary("+", MetricAggregate("avg", "kills"), MetricCall("round", inner)).right.args == (inner,)

    # 3) 构造校验与报错文案（先聚合函数名、再指标名）
    unknown_tail = f"（可选: {AGG_OPTIONS}）"
    assert _val_err(lambda: MetricAggregate("mode", "kills")) == f"未知聚合函数 'mode'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("mode", "")) == f"未知聚合函数 'mode'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("AVG", "kills")) == f"未知聚合函数 'AVG'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate(None, "kills")) == f"未知聚合函数 None{unknown_tail}"
    assert _val_err(lambda: MetricAggregate(["avg"], "kills")) == f"未知聚合函数 ['avg']{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("AVG", "")) == f"未知聚合函数 'AVG'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("avg", "")) == "聚合函数的指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricAggregate("avg", None)) == "聚合函数的指标名必须是非空字符串，得到 None"
    assert _val_err(lambda: MetricAggregate("avg", 5)) == "聚合函数的指标名必须是非空字符串，得到 5"
    assert _val_err(lambda: MetricAggregate("avg", ["kills"])) == "聚合函数的指标名必须是非空字符串，得到 ['kills']"
    assert _val_err(lambda: MetricAggregate("count", "")) == "聚合函数的指标名必须是非空字符串，得到 ''"
    # 作为算术操作数被接受；其它位置 / 旧报错文案不变
    assert MetricCompare("kills", ">=", MetricAggregate("avg", "kills")).right == MetricAggregate("avg", "kills")
    assert _val_err(lambda: MetricBinary("+", MetricAggregate("avg", "kills"), None)) == OPERAND_TAIL + "None"
    assert _val_err(lambda: MetricBinary("+", MetricAggregate("avg", "kills"), "")) == "算术表达式里的指标名必须是非空字符串，得到 ''"
    assert MetricCall("abs", MetricAggregate("avg", "kills")).args == (MetricAggregate("avg", "kills"),)
    assert _val_err(lambda: MetricCall("abs", True)) == "算术表达式操作数不能是 bool，得到 True"
    assert (
        _val_err(lambda: MetricCompare(MetricAggregate("avg", "kills"), "~", 1))
        == "未知比较运算符 '~'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert _val_err(lambda: MetricCompare(MetricAggregate("avg", "kills"), ">=", None)) == OPERAND_TAIL + "None"

    # 4) normalize_filter / check_filter_expr
    node = MetricCompare("kills", ">=", MetricAggregate("avg", "kills"))
    assert normalize_filter(node) is node
    assert check_filter_expr(node) is node
    assert normalize_filter([node, node]) == MetricAll((node, node))
    assert normalize_filter({"all": [node, {"not": MetricCompare("kills", ">=", 1)}]}) == MetricAll(
        (node, MetricNot(MetricCompare("kills", ">=", 1)))
    )
    assert normalize_filter({"any": [node, MetricCompare("steps", "<", 2)]}) == MetricAny(
        (node, MetricCompare("steps", "<", 2))
    )
    assert normalize_filter(MetricNot(MetricNot(node))) == node
    assert normalize_filter([node, [node]]) == MetricAll((node, node))
    # 直接传 MetricAggregate 被拒：独立 / check_filter_expr / 嵌 MetricAll / all / not / 序列
    avg_msg = "聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    assert _val_err(lambda: normalize_filter(MetricAggregate("avg", "kills"))) == avg_msg
    assert _val_err(lambda: check_filter_expr(MetricAggregate("avg", "kills"))) == avg_msg
    assert _val_err(lambda: MetricAll((MetricAggregate("avg", "kills"),))) == avg_msg
    assert _val_err(lambda: normalize_filter({"all": [MetricAggregate("avg", "kills")]})) == avg_msg
    assert _val_err(lambda: normalize_filter({"not": MetricAggregate("avg", "kills")})) == avg_msg
    assert _val_err(lambda: normalize_filter([MetricCompare("kills", ">=", 1), MetricAggregate("avg", "kills")])) == avg_msg
    assert (
        _val_err(lambda: normalize_filter(MetricAggregate("count", "nil")))
        == "聚合节点 count(nil) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricAggregate("sum", "total_reclaimed_kb")))
        == "聚合节点 sum(total_reclaimed_kb) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    # 旧契约与 7.47 / 7.48 文案不变
    assert (
        _val_err(lambda: normalize_filter(MetricCall("abs", "kills")))
        == "算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricBinary("+", "kills", 1)))
        == "算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert normalize_filter(("kills", ">=", 2)) == MetricWhere("kills", ">=", 2)
    assert normalize_where(("kills", ">=", 2)) == (MetricWhere("kills", ">=", 2),)
    assert _val_err(lambda: normalize_where(MetricCompare("kills", ">=", 2))) == UNSUPPORTED_COMPARE
    assert _val_err(lambda: check_filter_where(MetricCompare("kills", ">=", 2))) == UNSUPPORTED_COMPARE
    assert check_filter_where(("kills", ">=", 2)) == (MetricWhere("kills", ">=", 2),)
    assert _val_err(lambda: check_filter_expr([])) == FILTER_GRID_NO_CONDITIONS
    assert normalize_filter(None) is None
    assert normalize_filter([]) is None
    assert describe_filter(None) == "（空）"

    # 5) describe_filter / _describe_arith
    assert describe_filter(MetricCompare("kills", ">=", MetricAggregate("avg", "kills"))) == "kills >= avg(kills)"
    assert (
        describe_filter(MetricCompare(MetricAggregate("max", "free"), ">=", MetricCall("round", "kills")))
        == "max(free) >= round(kills)"
    )
    assert (
        describe_filter(MetricCompare(MetricBinary("-", "kills", MetricAggregate("avg", "kills")), ">=", 1))
        == "(kills - avg(kills)) >= 1"
    )
    assert (
        describe_filter(MetricCompare(MetricBinary("*", MetricAggregate("avg", "kills"), 2), ">=", 3))
        == "(avg(kills) * 2) >= 3"
    )
    assert (
        describe_filter(MetricCompare(MetricCall("clamp", "kills", 0, MetricAggregate("avg", "steps")), "==", 2))
        == "clamp(kills, 0, avg(steps)) == 2"
    )
    assert (
        describe_filter(
            MetricCompare(
                MetricCall("ceil", MetricBinary("/", "free", MetricAggregate("max", "steps"))), ">=", 1
            )
        )
        == "ceil((free / max(steps))) >= 1"
    )
    assert (
        describe_filter(MetricCompare(MetricAggregate("count", "kills"), "==", 4)) == "count(kills) == 4"
    )
    assert (
        describe_filter(MetricCompare(MetricAggregate("sum", "kills"), ">", MetricAggregate("avg", "kills")))
        == "sum(kills) > avg(kills)"
    )
    assert (
        describe_filter(
            [MetricCompare("kills", ">=", 1), MetricCompare("kills", ">=", MetricAggregate("avg", "kills"))]
        )
        == "kills >= 1 且 kills >= avg(kills)"
    )
    assert (
        describe_filter({"not": MetricCompare("kills", "<", MetricAggregate("avg", "kills"))})
        == "非(kills < avg(kills))"
    )

    # 6) compute_aggregates：取值 / 顺序 / 去重 / 空表达式 / None 跳过 / 空候选集
    points = _agg_points()
    a, b, c = points

    def agg_value(agg, pts=None, getter=_synth_getter):
        return compute_aggregates(
            MetricCompare(agg, ">=", 0), points if pts is None else pts, metric_getter=getter
        )[agg]

    assert agg_value(MetricAggregate("sum", "kills")) == 6.5
    assert agg_value(MetricAggregate("avg", "kills")) == AVG_KILLS
    assert agg_value(MetricAggregate("min", "kills")) == 0.0
    assert agg_value(MetricAggregate("max", "kills")) == 4.0
    assert agg_value(MetricAggregate("count", "kills")) == 3.0
    assert agg_value(MetricAggregate("sum", "steps")) == 9.0
    assert agg_value(MetricAggregate("avg", "steps")) == AVG_STEPS
    assert agg_value(MetricAggregate("min", "steps")) == 2.0
    assert agg_value(MetricAggregate("max", "steps")) == 5.0
    assert agg_value(MetricAggregate("sum", "free")) == 18.0
    assert agg_value(MetricAggregate("avg", "free")) == AVG_FREE
    assert agg_value(MetricAggregate("min", "free")) == 3.0
    assert agg_value(MetricAggregate("max", "free")) == 10.0
    assert agg_value(MetricAggregate("sum", "zero")) == 0.0
    assert agg_value(MetricAggregate("avg", "zero")) == 0.0
    assert agg_value(MetricAggregate("min", "zero")) == 0.0
    assert agg_value(MetricAggregate("max", "zero")) == 0.0
    assert agg_value(MetricAggregate("count", "zero")) == 3.0
    assert agg_value(MetricAggregate("count", "text")) == 3.0
    assert agg_value(MetricAggregate("count", "flag")) == 3.0
    assert agg_value(MetricAggregate("count", "nil")) == 0.0
    assert isinstance(agg_value(MetricAggregate("count", "kills")), float)
    # 顺序 = 表达式先左后右首次出现；去重
    both = MetricCompare(
        MetricBinary("+", MetricAggregate("avg", "kills"), MetricAggregate("max", "free")), ">=", 1
    )
    both_map = compute_aggregates(both, points, metric_getter=_synth_getter)
    assert list(both_map) == [MetricAggregate("avg", "kills"), MetricAggregate("max", "free")]
    assert both_map == {
        MetricAggregate("avg", "kills"): AVG_KILLS,
        MetricAggregate("max", "free"): 10.0,
    }
    dup = MetricCompare(MetricAggregate("avg", "kills"), ">=", MetricAggregate("avg", "kills"))
    assert list(compute_aggregates(dup, points, metric_getter=_synth_getter)) == [MetricAggregate("avg", "kills")]
    nested = MetricCompare(
        MetricCall("clamp", "kills", 0, MetricAggregate("avg", "steps")),
        ">=",
        MetricAggregate("avg", "steps"),
    )
    assert list(compute_aggregates(nested, points, metric_getter=_synth_getter)) == [
        MetricAggregate("avg", "steps")
    ]
    # 没有聚合 → {}（不遍历 points）；空条件 / None → {}
    assert compute_aggregates(None, points, metric_getter=_synth_getter) == {}
    assert compute_aggregates([], points, metric_getter=_synth_getter) == {}
    assert compute_aggregates(("kills", ">=", 1), points, metric_getter=_synth_getter) == {}
    assert compute_aggregates(MetricCompare("kills", ">=", 1), points, metric_getter=_synth_getter) == {}
    # 迭代器入参只遍历一次（长度在报错文案里仍准确）
    assert compute_aggregates(dup, iter(points), metric_getter=_synth_getter) == {
        MetricAggregate("avg", "kills"): AVG_KILLS
    }
    # None 跳过：x 取值 [None, 4, None, 2]
    mixed = [
        SimpleNamespace(name="m0", summary={"x": None}),
        SimpleNamespace(name="m1", summary={"x": 4}),
        SimpleNamespace(name="m2", summary={"x": None}),
        SimpleNamespace(name="m3", summary={"x": 2}),
    ]
    assert agg_value(MetricAggregate("sum", "x"), mixed) == 6.0
    assert agg_value(MetricAggregate("avg", "x"), mixed) == 3.0
    assert agg_value(MetricAggregate("min", "x"), mixed) == 2.0
    assert agg_value(MetricAggregate("max", "x"), mixed) == 4.0
    assert agg_value(MetricAggregate("count", "x"), mixed) == 2.0
    # 空候选集：count → 0.0，其余 → 没有任何数值（共 0 个点）
    assert agg_value(MetricAggregate("count", "kills"), []) == 0.0
    assert (
        _val_err(lambda: agg_value(MetricAggregate("avg", "kills"), []))
        == "聚合函数 'avg' 的指标 'kills' 在候选点集里没有任何数值（共 0 个点）"
    )
    # 聚合报错：没有任何数值 / bool / 非数值 / NaN / 未知指标
    for name in ("min", "max", "sum", "avg"):
        assert (
            _val_err(lambda n=name: agg_value(MetricAggregate(n, "nil")))
            == f"聚合函数 {name!r} 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）"
        )
    assert agg_value(MetricAggregate("count", "nil")) == 0.0
    for name in ("min", "max", "sum", "avg"):
        assert (
            _val_err(lambda n=name: agg_value(MetricAggregate(n, "flag")))
            == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
        )
        assert (
            _val_err(lambda n=name: agg_value(MetricAggregate(n, "text")))
            == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
        )
        assert (
            _val_err(lambda n=name: agg_value(MetricAggregate(n, "nan")))
            == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
        )
    assert _val_err(lambda: agg_value(MetricAggregate("avg", "bogus"))) == "未知指标 'bogus'"
    assert _val_err(lambda: agg_value(MetricAggregate("count", "bogus"))) == "未知指标 'bogus'"
    # 无求值上下文：_arith_value / _compare_matches 直接调用
    assert (
        _val_err(lambda: mgf._arith_value(MetricAggregate("avg", "kills"), a, _synth_getter))
        == f"聚合函数 avg(kills) 需要在候选点集上求值{NO_CONTEXT}"
    )
    assert (
        _val_err(lambda: mgf._compare_matches(node, a, _synth_getter))
        == f"聚合函数 avg(kills) 需要在候选点集上求值{NO_CONTEXT}"
    )
    # 传了 aggregates 但缺该节点同样报错
    assert (
        _val_err(lambda: mgf._arith_value(MetricAggregate("sum", "kills"), a, _synth_getter, {}))
        == f"聚合函数 sum(kills) 需要在候选点集上求值{NO_CONTEXT}"
    )
    # _arith_value 带上下文时直接取预求值（不依赖 point）
    assert mgf._arith_value(avg_kills, b, _synth_getter, {avg_kills: AVG_KILLS}) == AVG_KILLS

    # 7) filter_by_metrics：跨点聚合过滤
    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    def names(kept):
        return [p.name for p in kept]

    # kills [4, 0, 2.5]：avg = 6.5/3 ≈ 2.1667
    assert names(keep(MetricCompare("kills", ">", MetricAggregate("avg", "kills")))) == ["a", "c"]
    assert keep(MetricCompare("kills", ">", MetricAggregate("avg", "kills"))) == (a, c)
    assert names(keep(MetricCompare("kills", ">=", MetricAggregate("avg", "kills")))) == ["a", "c"]
    assert names(keep(MetricCompare("kills", "<", MetricAggregate("avg", "kills")))) == ["b"]
    assert names(keep(MetricCompare("kills", "==", MetricAggregate("max", "kills")))) == ["a"]
    assert names(keep(MetricCompare("kills", "==", MetricAggregate("min", "kills")))) == ["b"]
    assert names(keep(MetricCompare(MetricBinary("-", "kills", MetricAggregate("avg", "kills")), ">=", 1))) == ["a"]
    assert names(keep(MetricCompare(MetricBinary("*", "kills", 2), ">=", MetricAggregate("sum", "kills")))) == ["a"]
    # steps [2, 5, 2]：avg = 3.0
    assert names(keep(MetricCompare("steps", ">", MetricAggregate("avg", "steps")))) == ["b"]
    assert names(keep(MetricCompare("steps", ">=", MetricAggregate("avg", "steps")))) == ["b"]
    assert names(keep(MetricCompare("steps", "<=", MetricAggregate("min", "steps")))) == ["a", "c"]
    assert names(keep(MetricCompare(MetricCall("round", MetricAggregate("avg", "steps")), "==", 3))) == ["a", "b", "c"]
    # free [10, 3, 5]：avg = 6.0
    assert names(keep(MetricCompare("free", ">=", MetricAggregate("avg", "free")))) == ["a"]
    assert names(keep(MetricCompare("free", "<", MetricAggregate("avg", "free")))) == ["b", "c"]
    assert names(keep(MetricCompare("free", ">", MetricAggregate("min", "free")))) == ["a", "c"]
    # 标量函数里嵌聚合 / 聚合里套标量函数
    assert (
        names(
            keep(
                MetricCompare(
                    MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("avg", "kills"))), ">=", 1
                )
            )
        )
        == ["a", "b"]
    )
    assert (
        names(
            keep(
                MetricCompare(
                    MetricCall("clamp", "kills", 0, MetricCall("floor", MetricAggregate("avg", "kills"))),
                    "==",
                    2,
                )
            )
        )
        == ["a", "c"]
    )
    assert names(keep(MetricCompare(MetricAggregate("sum", "kills"), ">", MetricAggregate("avg", "kills")))) == [
        "a",
        "b",
        "c",
    ]
    # count：数非 None 点数（bool / 字符串照数）
    assert names(keep(MetricCompare(MetricAggregate("count", "text"), "==", 3))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricAggregate("count", "flag"), "==", 3))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricAggregate("count", "nil"), "==", 0))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricAggregate("count", "steps"), "==", 3))) == ["a", "b", "c"]
    # all / any 组合
    combo = {
        "all": [
            MetricCompare("kills", ">=", MetricAggregate("avg", "kills")),
            MetricCompare("free", ">=", MetricAggregate("avg", "free")),
        ]
    }
    assert names(keep(combo)) == ["a"]
    assert names(keep(combo)) == names(keep(MetricAll((MetricCompare("kills", ">=", MetricAggregate("avg", "kills")), MetricCompare("free", ">=", MetricAggregate("avg", "free"))))))
    assert (
        names(
            keep(
                {
                    "any": [
                        MetricCompare("kills", ">", MetricAggregate("avg", "kills")),
                        MetricCompare("steps", ">", MetricAggregate("avg", "steps")),
                    ]
                }
            )
        )
        == ["a", "b", "c"]
    )
    assert (
        names(
            keep(
                {
                    "all": [
                        MetricCompare("kills", ">=", MetricAggregate("avg", "kills")),
                        {"not": MetricCompare("free", "<", MetricAggregate("avg", "free"))},
                    ]
                }
            )
        )
        == ["a"]
    )
    # 空结果：filter_by_metrics 返回空元组（空结果报错由各 filter_grid 负责）
    assert keep(MetricCompare("kills", ">", MetricAggregate("max", "kills"))) == ()
    # 旧写法 / 空条件不受影响
    assert names(keep(MetricCompare("kills", ">=", 1))) == ["a", "c"]
    assert names(keep(("kills", ">=", 1))) == ["a", "c"]
    assert keep(None) == (a, b, c)

    # 8) 聚合先于逐点过滤求值：nil 的 None 文案让位于聚合的「没有任何数值」；未知指标左右两侧
    assert (
        _val_err(lambda: keep(MetricCompare("nil", ">=", MetricAggregate("avg", "nil"))))
        == "聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）"
    )
    assert (
        _val_err(lambda: keep(MetricCompare("kills", ">=", MetricAggregate("avg", "bogus"))))
        == "未知指标 'bogus'"
    )
    assert _val_err(lambda: keep(MetricCompare("bogus", ">=", MetricAggregate("avg", "kills")))) == "未知指标 'bogus'"
    # 聚合是表达式级预求值：OR 首支短路也不跳过聚合求值（nil 聚合照样先报错）
    short = MetricAny(
        (MetricWhere("kills", "==", 4), MetricCompare("kills", ">=", MetricAggregate("avg", "nil")))
    )
    assert (
        _val_err(lambda: keep(short))
        == "聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）"
    )
    # 逐点阶段仍然短路：单点 a 上 OR 首支为真，右侧的 abs("nope") 不求值
    assert (
        filter_by_metrics(
            [a],
            MetricAny(
                (MetricWhere("kills", "==", 4), MetricCompare(MetricCall("abs", "nope"), ">=", 0))
            ),
            metric_getter=_synth_getter,
        )
        == (a,)
    )
    # 非聚合求值报错保持 7.47 文案：kills - avg(kills) 与 nul 指标比较
    assert (
        _val_err(lambda: keep(MetricCompare("text", ">=", MetricAggregate("avg", "kills"))))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )

    # 9) 原表不变
    assert names(points) == ["a", "b", "c"]
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]


# ---------------------------------------------------------------------------
# HA：走查 D 4 点 WhatIfResult（lmkd_whatif）
# ---------------------------------------------------------------------------


def test_agg_filter_on_walkthrough_d_lmkd():
    """走查 HA：走查 D 2×2 网格 —— 跨点聚合过滤 / 嵌套 / 布尔组合 / 报错 / 原网格不变。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    # 1) reclaimed_file_kb >= avg(reclaimed_file_kb)（avg = 2800 / 4 = 700）→ P2 / P3
    avg_reclaimed = MetricAggregate("avg", "reclaimed_file_kb")
    above = res.filter_grid(MetricCompare("reclaimed_file_kb", ">=", avg_reclaimed))
    assert isinstance(above, WhatIfResult) and above is not res
    assert _ids(above.points) == (id(p2), id(p3))
    assert above.axis_names == res.axis_names
    assert above.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert above.values("reclaimed_file_kb") == [800, 800]
    assert above.values("kills") == [0, 0]

    # 2) reclaimed_file_kb < avg(reclaimed_file_kb) → P0 / P1
    below = res.filter_grid(MetricCompare("reclaimed_file_kb", "<", avg_reclaimed))
    assert _ids(below.points) == (id(p0), id(p1))
    assert below.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert below.values("reclaimed_file_kb") == [600, 600]
    assert below.values("kills") == [1, 0]
    assert len(above) + len(below) == 4

    # 3) kills > avg(kills)（avg = 1 / 4 = 0.25）→ 仅 P0
    killed = res.filter_grid(MetricCompare("kills", ">", MetricAggregate("avg", "kills")))
    assert _ids(killed.points) == (id(p0),)
    assert killed.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert killed.values("kills") == [1]
    assert killed.values("first_kill_step") == [2]

    # 4) kills == max(kills) → P0；kills == min(kills) → P1 / P2 / P3（min = 0）
    at_max = res.filter_grid(MetricCompare("kills", "==", MetricAggregate("max", "kills")))
    assert _ids(at_max.points) == (id(p0),)
    assert at_max.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    at_min = res.filter_grid(MetricCompare("kills", "==", MetricAggregate("min", "kills")))
    assert _ids(at_min.points) == (id(p1), id(p2), id(p3))
    assert at_min.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert at_min.values("kills") == [0, 0, 0]

    # 5) backpressure_steps <= avg(backpressure_steps)（avg = 4 / 4 = 1.0）→ P0 / P1
    low_bp = res.filter_grid(
        MetricCompare("backpressure_steps", "<=", MetricAggregate("avg", "backpressure_steps"))
    )
    assert _ids(low_bp.points) == (id(p0), id(p1))
    assert low_bp.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low_bp.values("backpressure_steps") == [0, 0]

    # 6) abs(kills - backpressure_steps) >= avg(backpressure_steps) → P0（1）/ P2（2）/ P3（2）；P1 为 0
    deviation = res.filter_grid(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "kills", "backpressure_steps")),
            ">=",
            MetricAggregate("avg", "backpressure_steps"),
        )
    )
    assert _ids(deviation.points) == (id(p0), id(p2), id(p3))
    assert deviation.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert deviation.values("kills") == [1, 0, 0]
    assert deviation.values("backpressure_steps") == [0, 2, 2]

    # 7) all(kills >= avg(kills), backpressure_steps <= avg(backpressure_steps)) → 仅 P0
    combo = res.filter_grid(
        {
            "all": [
                MetricCompare("kills", ">=", MetricAggregate("avg", "kills")),
                MetricCompare("backpressure_steps", "<=", MetricAggregate("avg", "backpressure_steps")),
            ]
        }
    )
    assert _ids(combo.points) == (id(p0),)
    assert combo.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert combo.values("kills") == [1]

    # 8) any(kills == max(kills), reclaimed_file_kb >= max(reclaimed_file_kb)) → P0 / P2 / P3
    either = res.filter_grid(
        {
            "any": [
                MetricCompare("kills", "==", MetricAggregate("max", "kills")),
                MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("max", "reclaimed_file_kb")),
            ]
        }
    )
    assert _ids(either.points) == (id(p0), id(p2), id(p3))
    assert either.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert either.values("reclaimed_file_kb") == [600, 800, 800]

    # 9) kills >= avg(kills) * 2（0.5）→ 仅 P0（算术子式里嵌聚合）
    doubled = res.filter_grid(
        MetricCompare("kills", ">=", MetricBinary("*", MetricAggregate("avg", "kills"), 2))
    )
    assert _ids(doubled.points) == (id(p0),)

    # 10) count：count(kills) == 4 / count(first_kill_step) == 1 → 全留；avg(first_kill_step) == 2（跳过 None）→ 全留
    all_ids = (id(p0), id(p1), id(p2), id(p3))
    full_axes = {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    counted = res.filter_grid(MetricCompare(MetricAggregate("count", "kills"), "==", 4))
    assert _ids(counted.points) == all_ids
    assert counted.axis_values == full_axes
    counted_step = res.filter_grid(MetricCompare(MetricAggregate("count", "first_kill_step"), "==", 1))
    assert _ids(counted_step.points) == all_ids
    assert counted_step.axis_values == full_axes
    avg_step = res.filter_grid(MetricCompare(MetricAggregate("avg", "first_kill_step"), "==", 2))
    assert _ids(avg_step.points) == all_ids
    assert avg_step.axis_values == full_axes

    # 11) 标量函数套聚合：sqrt(avg(kills)) >= 0.5（sqrt(0.25) = 0.5）→ 全留；round(avg(reclaimed_file_kb) / 100) == 7 → 全留
    rooted = res.filter_grid(
        MetricCompare(MetricCall("sqrt", MetricAggregate("avg", "kills")), ">=", 0.5)
    )
    assert _ids(rooted.points) == all_ids
    rounded = res.filter_grid(
        MetricCompare(
            MetricCall("round", MetricBinary("/", MetricAggregate("avg", "reclaimed_file_kb"), 100)),
            "==",
            7,
        )
    )
    assert _ids(rounded.points) == all_ids

    # 12) 四种写法等价：直接节点 / {"all": [...]} / 单元素序列 / 双重取反
    root_node = MetricCompare("reclaimed_file_kb", ">=", avg_reclaimed)
    for where in (root_node, {"all": [root_node]}, [root_node], MetricNot(MetricNot(root_node))):
        other = res.filter_grid(where)
        assert other is not res and other is not above
        assert _ids(other.points) == (id(p2), id(p3))
        assert other.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert other.values("reclaimed_file_kb") == [800, 800]

    # 13) 空结果文案带聚合描述
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("kills", ">", MetricAggregate("max", "kills"))))
        == "按指标条件 kills > max(kills) 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("reclaimed_file_kb", ">", MetricAggregate("max", "reclaimed_file_kb"))))
        == "按指标条件 reclaimed_file_kb > max(reclaimed_file_kb) 过滤后没有任何点（当前网格共 4 个点）"
    )
    # 14) None 派生指标：聚合跳过 None（avg 已求成 2.0），但逐点比较 first_kill_step 在 P1 处 None 报错
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("first_kill_step", ">=", MetricAggregate("avg", "first_kill_step"))))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 15) 未知指标（聚合侧 / 逐点侧）
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("kills", ">=", MetricAggregate("avg", "nope"))))
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("nope", ">=", MetricAggregate("avg", "kills"))))
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    # 16) 聚合节点直接当条件被拒
    assert (
        _val_err(lambda: res.filter_grid(MetricAggregate("avg", "kills")))
        == "聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: res.filter_grid({"not": MetricAggregate("max", "kills")}))
        == "聚合节点 max(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    # 17) 旧写法（MetricWhere 三元组）照旧 → P0；空条件
    legacy = res.filter_grid(("kills", ">=", 1))
    assert _ids(legacy.points) == (id(p0),)
    assert legacy.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 18) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("first_kill_step") == [2, None, None, None]


# ---------------------------------------------------------------------------
# HB：走查 O 6 点 + 走查 P 6 点 MemcgWhatIfResult（memcg_whatif）
# ---------------------------------------------------------------------------


def test_agg_filter_on_walkthrough_o_and_p_memcg():
    """走查 HB：走查 O（bg.high × zram）与走查 P（app.max × compress_ratio）的跨点聚合过滤。"""
    res = _walk_o_grid()
    assert len(res) == 6
    assert res.axis_names == (BG_HIGH, ZRAM)
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = res.points

    # O：throttled_steps [0, 0, 3, 1, 2, 0]：sum 6 / avg 1.0 / max 3 / min 0
    # 1) throttled > avg(throttled) → O2（3）/ O4（2）
    over = res.filter_grid(
        MetricCompare("group.bg.throttled_steps", ">", MetricAggregate("avg", "group.bg.throttled_steps"))
    )
    assert isinstance(over, MemcgWhatIfResult) and over is not res
    assert _ids(over.points) == (id(o2), id(o4))
    assert over.axis_names == res.axis_names
    assert over.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert over.values("group.bg.throttled_steps") == [3, 2]

    # 2) throttled <= avg(throttled)（<= 1.0）→ O0（0）/ O1（0）/ O3（1）/ O5（0）
    under = res.filter_grid(
        MetricCompare("group.bg.throttled_steps", "<=", MetricAggregate("avg", "group.bg.throttled_steps"))
    )
    assert _ids(under.points) == (id(o0), id(o1), id(o3), id(o5))
    assert under.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert under.values("group.bg.throttled_steps") == [0, 0, 1, 0]

    # 3) swapped >= avg(swapped)（sum 1500 / 6 = 250）→ O3（900）/ O5（600）
    swapped_avg = res.filter_grid(
        MetricCompare("group.bg.swapped_kb", ">=", MetricAggregate("avg", "group.bg.swapped_kb"))
    )
    assert _ids(swapped_avg.points) == (id(o3), id(o5))
    assert swapped_avg.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert swapped_avg.values("group.bg.swapped_kb") == [900, 600]

    # 4) swapped == max(swapped) → O3；swapped <= avg(swapped) → O0 / O1 / O2 / O4
    swapped_max = res.filter_grid(
        MetricCompare("group.bg.swapped_kb", "==", MetricAggregate("max", "group.bg.swapped_kb"))
    )
    assert _ids(swapped_max.points) == (id(o3),)
    assert swapped_max.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    assert swapped_max.values("group.bg.swapped_kb") == [900]
    swapped_low = res.filter_grid(
        MetricCompare("group.bg.swapped_kb", "<", MetricAggregate("avg", "group.bg.swapped_kb"))
    )
    assert _ids(swapped_low.points) == (id(o0), id(o1), id(o2), id(o4))
    assert swapped_low.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert swapped_low.values("group.bg.swapped_kb") == [0, 0, 0, 0]

    # 5) free_kb [2700, 2700, 2900, 3350, 2900, 3200]：sum 17750 / avg 2958.333…；> avg → O3 / O5；<= avg → O0 / O1 / O2 / O4
    free_high = res.filter_grid(MetricCompare("free_kb", ">", MetricAggregate("avg", "free_kb")))
    assert _ids(free_high.points) == (id(o3), id(o5))
    assert free_high.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert free_high.values("free_kb") == [3_350, 3_200]
    free_low = res.filter_grid(MetricCompare("free_kb", "<=", MetricAggregate("avg", "free_kb")))
    assert _ids(free_low.points) == (id(o0), id(o1), id(o2), id(o4))
    assert free_low.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert free_low.values("free_kb") == [2_700, 2_700, 2_900, 2_900]

    # 6) free_kb <= min(free_kb) → O0 / O1
    free_min = res.filter_grid(MetricCompare("free_kb", "<=", MetricAggregate("min", "free_kb")))
    assert _ids(free_min.points) == (id(o0), id(o1))
    assert free_min.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
    assert free_min.values("free_kb") == [2_700, 2_700]

    # 7) all(free_kb >= avg(free_kb), throttled <= max(throttled)) → O3 / O5
    combo = res.filter_grid(
        {
            "all": [
                MetricCompare("free_kb", ">=", MetricAggregate("avg", "free_kb")),
                MetricCompare("group.bg.throttled_steps", "<=", MetricAggregate("max", "group.bg.throttled_steps")),
            ]
        }
    )
    assert _ids(combo.points) == (id(o3), id(o5))
    assert combo.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert combo.values("free_kb") == [3_350, 3_200]

    # 8) any(swapped == max(swapped), free_kb == max(free_kb)) → O3 / O5 中 swapped max 是 O3，free max 是 O3 → 仅 O3
    either = res.filter_grid(
        {
            "any": [
                MetricCompare("group.bg.swapped_kb", "==", MetricAggregate("max", "group.bg.swapped_kb")),
                MetricCompare("free_kb", "==", MetricAggregate("max", "free_kb")),
            ]
        }
    )
    assert _ids(either.points) == (id(o3),)
    assert either.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}

    # 9) throttled < min(throttled) + 1 → < 1 → O0 / O1 / O5
    near_min = res.filter_grid(
        MetricCompare(
            "group.bg.throttled_steps",
            "<",
            MetricBinary("+", MetricAggregate("min", "group.bg.throttled_steps"), 1),
        )
    )
    assert _ids(near_min.points) == (id(o0), id(o1), id(o5))
    assert near_min.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert near_min.values("group.bg.throttled_steps") == [0, 0, 0]

    # 10) round(avg(free_kb) / 100) == 30（2958.333 / 100 = 29.5833 → 30）→ 全留；count(swapped) == 6 → 全留
    full_ids = (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    full_axes = {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    rounded = res.filter_grid(
        MetricCompare(
            MetricCall("round", MetricBinary("/", MetricAggregate("avg", "free_kb"), 100)), "==", 30
        )
    )
    assert _ids(rounded.points) == full_ids
    assert rounded.axis_values == full_axes
    counted = res.filter_grid(MetricCompare(MetricAggregate("count", "group.bg.swapped_kb"), "==", 6))
    assert _ids(counted.points) == full_ids
    assert counted.axis_values == full_axes

    # 11) 空结果 / 未知指标 / 直接当条件被拒 / 空条件 / 原 O 网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("group.bg.throttled_steps", ">", MetricAggregate("max", "group.bg.throttled_steps"))
            )
        )
        == "按指标条件 group.bg.throttled_steps > max(group.bg.throttled_steps) 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("avg", "bogus"))))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricAggregate("min", "free_kb")))
        == "聚合节点 min(free_kb) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 6
    assert _ids(res.points) == full_ids
    assert res.axis_values == full_axes
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # ---- 走查 P ----
    res = _walk_p_grid()
    assert len(res) == 6
    assert res.axis_names == (APP_MAX, CR)
    assert res.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert res.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert res.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = res.points

    # P：oom_kills_total [0, 0, 1, 1, 0, 0]：sum 2 / avg 0.3333… / max 1 / min 0
    # 12) oom_kills_total > avg(oom_kills_total) → P2 / P3
    oom = res.filter_grid(
        MetricCompare("oom_kills_total", ">", MetricAggregate("avg", "oom_kills_total"))
    )
    assert isinstance(oom, MemcgWhatIfResult) and oom is not res
    assert _ids(oom.points) == (id(p2), id(p3))
    assert oom.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert oom.values("oom_kills_total") == [1, 1]

    # 13) free_kb [3250, 3375, 3450, 3475, 3250, 3375]：sum 20175 / avg 3362.5
    #     free_kb > avg → P1（3375）/ P2（3450）/ P3（3475）/ P5（3375）
    free_over = res.filter_grid(MetricCompare("free_kb", ">", MetricAggregate("avg", "free_kb")))
    assert _ids(free_over.points) == (id(p1), id(p2), id(p3), id(p5))
    assert free_over.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert free_over.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
    # 14) free_kb >= max(free_kb) - 25（3475 - 25 = 3450）→ P2（3450）/ P3（3475）
    near_max = res.filter_grid(
        MetricCompare(
            "free_kb", ">=", MetricBinary("-", MetricAggregate("max", "free_kb"), 25)
        )
    )
    assert _ids(near_max.points) == (id(p2), id(p3))
    assert near_max.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert near_max.values("free_kb") == [3_450, 3_475]
    # 15) free_kb < min(free_kb) + 100（3250 + 100 = 3350）→ P0（3250）/ P4（3250）
    near_min = res.filter_grid(
        MetricCompare(
            "free_kb", "<", MetricBinary("+", MetricAggregate("min", "free_kb"), 100)
        )
    )
    assert _ids(near_min.points) == (id(p0), id(p4))
    assert near_min.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert near_min.values("free_kb") == [3_250, 3_250]
    # 16) oom_kills_total >= max(oom_kills_total) → P2 / P3
    oom_max = res.filter_grid(
        MetricCompare("oom_kills_total", ">=", MetricAggregate("max", "oom_kills_total"))
    )
    assert _ids(oom_max.points) == (id(p2), id(p3))
    assert oom_max.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}

    # 17) first_oom_kill_step：count == 2 / avg == 3（跳过 None）→ 全留；round(avg(free_kb)) == 3362（银行家舍入 3362.5 → 3362）→ 全留
    full_ids = (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    full_axes = {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    counted = res.filter_grid(MetricCompare(MetricAggregate("count", "first_oom_kill_step"), "==", 2))
    assert _ids(counted.points) == full_ids
    assert counted.axis_values == full_axes
    averaged = res.filter_grid(MetricCompare(MetricAggregate("avg", "first_oom_kill_step"), "==", 3))
    assert _ids(averaged.points) == full_ids
    assert averaged.axis_values == full_axes
    banker = res.filter_grid(MetricCompare(MetricCall("round", MetricAggregate("avg", "free_kb")), "==", 3362))
    assert _ids(banker.points) == full_ids
    assert banker.axis_values == full_axes
    # 3362.5 按四舍五入也是 3363，但 Python round 是银行家舍入 → 3362；3363 不该命中
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricCall("round", MetricAggregate("avg", "free_kb")), "==", 3363)
            )
        )
        == "按指标条件 round(avg(free_kb)) == 3363 过滤后没有任何点（当前网格共 6 个点）"
    )

    # 18) 报错与不变性
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("first_oom_kill_step", ">=", MetricAggregate("avg", "first_oom_kill_step"))))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("free_kb", ">", MetricAggregate("max", "free_kb"))))
        == "按指标条件 free_kb > max(free_kb) 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricAggregate("max", "free_kb")))
        == "聚合节点 max(free_kb) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 6
    assert _ids(res.points) == full_ids
    assert res.axis_values == full_axes
    assert res.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert res.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]


# ---------------------------------------------------------------------------
# HC：CostBenefitReport（走查 G）+ MemcgCostBenefitReport（走查 Q）
# ---------------------------------------------------------------------------


def test_agg_filter_on_cost_benefit_reports():
    """走查 HC：走查 G 4 行与走查 Q 12 行报告的跨点聚合过滤。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)

    # G：peak_some [23, 26, 30, 33]：sum 112 / avg 28.0 / min 23 / max 33
    # 1) peak_some > avg(peak_some) → C（30）/ D（33）
    peak_high = cb.filter_grid(MetricCompare("peak_some", ">", MetricAggregate("avg", "peak_some")))
    assert isinstance(peak_high, CostBenefitReport) and peak_high is not cb
    assert _ids(peak_high.rows) == (id(r2), id(r3))
    assert _ids(peak_high.grid.points) == (id(g2), id(g3))
    assert peak_high.some_thresholds == (20.0,)
    assert peak_high.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in peak_high.rows] == [30.0, 33.0]

    # 2) peak_some <= avg(peak_some) → A（23）/ B（26）
    peak_low = cb.filter_grid(MetricCompare("peak_some", "<=", MetricAggregate("avg", "peak_some")))
    assert _ids(peak_low.rows) == (id(r0), id(r1))
    assert _ids(peak_low.grid.points) == (id(g0), id(g1))
    assert peak_low.some_thresholds == (6.0,)
    assert peak_low.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in peak_low.rows] == [23.0, 26.0]

    # 3) backpressure_steps [2, 2, 1, 1]：avg 1.5 / min 1 / max 2
    #    backpressure_steps >= avg → A / B；<= min → C / D
    steps_high = cb.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricAggregate("avg", "backpressure_steps"))
    )
    assert _ids(steps_high.rows) == (id(r0), id(r1))
    assert steps_high.some_thresholds == (6.0,)
    assert [r.backpressure_steps for r in steps_high.rows] == [2, 2]
    steps_low = cb.filter_grid(
        MetricCompare("backpressure_steps", "<=", MetricAggregate("min", "backpressure_steps"))
    )
    assert _ids(steps_low.rows) == (id(r2), id(r3))
    assert steps_low.some_thresholds == (20.0,)
    assert steps_low.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in steps_low.rows] == [1, 1]

    # 4) compress_ms 全 6.0：compress_ms == avg(compress_ms) → 全留；> avg → 空结果
    all_ids = (id(r0), id(r1), id(r2), id(r3))
    full_axes = ((6.0, 20.0), (0.0, 2.56))
    all_equal = cb.filter_grid(MetricCompare("compress_ms", "==", MetricAggregate("avg", "compress_ms")))
    assert _ids(all_equal.rows) == all_ids
    assert (all_equal.some_thresholds, all_equal.swap_cost_some_per_mb) == full_axes
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("compress_ms", ">", MetricAggregate("avg", "compress_ms"))))
        == "按指标条件 compress_ms > avg(compress_ms) 过滤后没有任何行（当前报告共 4 行）"
    )

    # 5) abs(peak_some - avg(peak_some)) >= 5 → A（|23-28| = 5）/ D（|33-28| = 5）；B / C 为 2
    spread = cb.filter_grid(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "peak_some", MetricAggregate("avg", "peak_some"))), ">=", 5
        )
    )
    assert _ids(spread.rows) == (id(r0), id(r3))
    assert _ids(spread.grid.points) == (id(g0), id(g3))
    assert spread.some_thresholds == (6.0, 20.0)
    assert spread.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in spread.rows] == [23.0, 33.0]

    # 6) 标量函数套聚合 / count / min：round(avg(peak_some)) == 28 → 全留；count(peak_some) == 4 → 全留；min(peak_some) >= 23 → 全留
    for where in (
        MetricCompare(MetricCall("round", MetricAggregate("avg", "peak_some")), "==", 28),
        MetricCompare(MetricAggregate("count", "peak_some"), "==", 4),
        MetricCompare(MetricAggregate("min", "peak_some"), ">=", 23),
    ):
        kept = cb.filter_grid(where)
        assert kept is not cb
        assert _ids(kept.rows) == all_ids
        assert (kept.some_thresholds, kept.swap_cost_some_per_mb) == full_axes

    # 7) 报错 / 旧写法 / 原报告不变
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">=", MetricAggregate("avg", "bogus"))))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricAggregate("avg", "peak_some")))
        == "聚合节点 avg(peak_some) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: cb.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    legacy = cb.filter_grid(("compress_ms", "==", 6.0))
    assert _ids(legacy.rows) == all_ids
    assert len(cb) == 4
    assert _ids(cb.rows) == all_ids
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]

    # ---- 走查 Q 12 行 ----
    mq = _walk_q_report()
    assert len(mq) == 12
    R = mq.rows
    GP = mq.grid.points
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)

    # Q：total_reclaimed_kb：sum 4600 / avg 383.333… / min 0 / max 1100
    # 8) total_reclaimed_kb > avg(total_reclaimed_kb) → R6 / R7（1100）/ R10 / R11（800）
    total_high = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">", MetricAggregate("avg", "total_reclaimed_kb"))
    )
    assert isinstance(total_high, MemcgCostBenefitReport) and total_high is not mq
    assert _ids(total_high.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(total_high.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert total_high.high_kb == (1_000, 1_600)
    assert total_high.zram_limit_kb == (1_000,)
    assert total_high.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in total_high.rows] == [1_100, 1_100, 800, 800]

    # 9) total_reclaimed_kb == min(total_reclaimed_kb) → R0 ~ R3（0）
    total_min = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", "==", MetricAggregate("min", "total_reclaimed_kb"))
    )
    assert _ids(total_min.rows) == (id(R[0]), id(R[1]), id(R[2]), id(R[3]))
    assert total_min.high_kb == (0,)
    assert total_min.zram_limit_kb == (0, 1_000)
    assert total_min.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in total_min.rows] == [0, 0, 0, 0]

    # 10) compress_ms：sum 7.5 / avg 0.625 / max 4.5；> avg → R7（4.5）/ R11（3.0）；== max → R7
    compress_high = mq.filter_grid(MetricCompare("compress_ms", ">", MetricAggregate("avg", "compress_ms")))
    assert _ids(compress_high.rows) == (id(R[7]), id(R[11]))
    assert _ids(compress_high.grid.points) == (id(GP[7]), id(GP[11]))
    assert compress_high.high_kb == (1_000, 1_600)
    assert compress_high.zram_limit_kb == (1_000,)
    assert compress_high.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in compress_high.rows] == [4.5, 3.0]
    compress_max = mq.filter_grid(MetricCompare("compress_ms", "==", MetricAggregate("max", "compress_ms")))
    assert _ids(compress_max.rows) == (id(R[7]),)
    assert _ids(compress_max.grid.points) == (id(GP[7]),)
    assert compress_max.high_kb == (1_000,)
    assert compress_max.zram_limit_kb == (1_000,)
    assert compress_max.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in compress_max.rows] == [4.5]

    # 11) total_reclaimed_kb >= max(total_reclaimed_kb) - 100（1100 - 100 = 1000）→ R6 / R7
    near_top = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">=", MetricBinary("-", MetricAggregate("max", "total_reclaimed_kb"), 100))
    )
    assert _ids(near_top.rows) == (id(R[6]), id(R[7]))
    assert near_top.high_kb == (1_000,)
    assert near_top.zram_limit_kb == (1_000,)
    assert near_top.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in near_top.rows] == [1_100, 1_100]

    # 12) any(total == max, compress_ms == max) → R6 / R7；abs(compress_ms - avg(compress_ms)) >= 2 → R7 / R11
    either = mq.filter_grid(
        {
            "any": [
                MetricCompare("total_reclaimed_kb", "==", MetricAggregate("max", "total_reclaimed_kb")),
                MetricCompare("compress_ms", "==", MetricAggregate("max", "compress_ms")),
            ]
        }
    )
    assert _ids(either.rows) == (id(R[6]), id(R[7]))
    assert either.high_kb == (1_000,)
    assert [r.total_reclaimed_kb for r in either.rows] == [1_100, 1_100]
    compress_dev = mq.filter_grid(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "compress_ms", MetricAggregate("avg", "compress_ms"))), ">=", 2
        )
    )
    assert _ids(compress_dev.rows) == (id(R[7]), id(R[11]))
    assert compress_dev.high_kb == (1_000, 1_600)
    assert compress_dev.zram_limit_kb == (1_000,)
    assert compress_dev.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in compress_dev.rows] == [4.5, 3.0]

    # 13) round(avg(total_reclaimed_kb)) == 383（383.333… → 383）→ 全留；count(compress_ms) == 12 → 全留
    all_rows = tuple(id(R[i]) for i in range(12))
    full_q = ((0, 1_000, 1_600), (0, 1_000), (0.0, 5.12))
    rounded = mq.filter_grid(
        MetricCompare(MetricCall("round", MetricAggregate("avg", "total_reclaimed_kb")), "==", 383)
    )
    assert _ids(rounded.rows) == all_rows
    assert (rounded.high_kb, rounded.zram_limit_kb, rounded.compress_ms_per_mb) == full_q
    counted = mq.filter_grid(MetricCompare(MetricAggregate("count", "compress_ms"), "==", 12))
    assert _ids(counted.rows) == all_rows
    assert (counted.high_kb, counted.zram_limit_kb, counted.compress_ms_per_mb) == full_q

    # 14) 空结果（简单 / 算术子式里嵌聚合）
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare("compress_ms", ">", MetricAggregate("max", "compress_ms"))))
        == "按指标条件 compress_ms > max(compress_ms) 过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare(
                    "total_reclaimed_kb", ">=", MetricBinary("*", MetricAggregate("avg", "total_reclaimed_kb"), 3)
                )
            )
        )
        == "按指标条件 total_reclaimed_kb >= (avg(total_reclaimed_kb) * 3) 过滤后没有任何行（当前报告共 12 行）"
    )
    # 15) 未知指标（行摘要 / 非行摘要指标）/ 直接当条件被拒 / 空条件
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare("compress_ms", ">=", MetricAggregate("avg", "group.bg.high_kb"))))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert (
        _val_err(lambda: mq.filter_grid(MetricAggregate("sum", "total_reclaimed_kb")))
        == "聚合节点 sum(total_reclaimed_kb) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: mq.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 16) 原报告不变
    assert len(mq) == 12
    assert _ids(mq.rows) == all_rows
    assert _ids(mq.grid.points) == tuple(id(GP[i]) for i in range(12))
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]


# ---------------------------------------------------------------------------
# HD：整机联动 what-if CP 2×2 + 代价-收益报告 DI 3 行
# ---------------------------------------------------------------------------


def test_agg_filter_on_global_whatif_and_report():
    """走查 HD：整机联动 CP 2×2 网格与 DI 3 行报告 —— 跨点聚合比较 / criteria 叠加 / 子报告重算 / 报错 / 原对象不变。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills > avg(lmkd_kills)（sum 6 / avg 1.5）→ (800, 0) / (800, 1 000)
    kills_high = res.filter_grid(MetricCompare("lmkd_kills", ">", MetricAggregate("avg", "lmkd_kills")))
    assert isinstance(kills_high, MemcgGlobalWhatIfResult) and kills_high is not res
    assert _ids(kills_high.points) == (id(pts[0]), id(pts[1]))
    assert kills_high.axis_names == res.axis_names
    assert kills_high.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert _cp_params(kills_high) == [(800, 0), (800, 1_000)]
    assert kills_high.values("lmkd_kills") == [2, 2]

    # 2) lmkd_kills <= avg(lmkd_kills) → (850, 0) / (850, 1 000)
    kills_low = res.filter_grid(MetricCompare("lmkd_kills", "<=", MetricAggregate("avg", "lmkd_kills")))
    assert _ids(kills_low.points) == (id(pts[2]), id(pts[3]))
    assert kills_low.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(kills_low) == [(850, 0), (850, 1_000)]
    assert kills_low.values("lmkd_kills") == [1, 1]

    # 3) lmkd_blocked_steps [0, 2, 3, 3]：sum 8 / avg 2.0 / max 3 / min 0
    #    blocked > avg → (850, 0) / (850, 1 000)；blocked >= avg → (800, 1 000) / (850, 0) / (850, 1 000)
    blocked_high = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">", MetricAggregate("avg", "lmkd_blocked_steps"))
    )
    assert _ids(blocked_high.points) == (id(pts[2]), id(pts[3]))
    assert blocked_high.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(blocked_high) == [(850, 0), (850, 1_000)]
    assert blocked_high.values("lmkd_blocked_steps") == [3, 3]
    blocked_ge = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("avg", "lmkd_blocked_steps"))
    )
    assert _ids(blocked_ge.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert blocked_ge.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(blocked_ge) == [(800, 1_000), (850, 0), (850, 1_000)]
    assert blocked_ge.values("lmkd_blocked_steps") == [2, 3, 3]

    # 4) lmkd_kills >= max(lmkd_kills) → (800, 0) / (800, 1 000)
    kills_max = res.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("max", "lmkd_kills")))
    assert _ids(kills_max.points) == (id(pts[0]), id(pts[1]))
    assert kills_max.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert kills_max.values("lmkd_kills") == [2, 2]

    # 5) all(lmkd_kills >= avg(lmkd_kills), lmkd_blocked_steps <= avg(lmkd_blocked_steps)) → (800, 0) / (800, 1 000)
    combo = res.filter_grid(
        {
            "all": [
                MetricCompare("lmkd_kills", ">=", MetricAggregate("avg", "lmkd_kills")),
                MetricCompare("lmkd_blocked_steps", "<=", MetricAggregate("avg", "lmkd_blocked_steps")),
            ]
        }
    )
    assert _ids(combo.points) == (id(pts[0]), id(pts[1]))
    assert combo.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert combo.values("lmkd_blocked_steps") == [0, 2]

    # 6) first_under_min_step [None, 1, 1, 1]：聚合跳过 None（count 3 / avg 1.0）→ 全留；但逐点比较 None 点报错
    all_pts = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    full_axes = {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    counted = res.filter_grid(MetricCompare(MetricAggregate("count", "first_under_min_step"), "==", 3))
    assert _ids(counted.points) == all_pts
    assert counted.axis_values == full_axes
    averaged = res.filter_grid(MetricCompare(MetricAggregate("avg", "first_under_min_step"), "==", 1))
    assert _ids(averaged.points) == all_pts
    assert averaged.axis_values == full_axes
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("first_under_min_step", ">=", MetricAggregate("avg", "first_under_min_step"))
            )
        )
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )

    # 7) 与 criteria 叠加：聚合基准是收窄后的候选子集（先 subset 再求聚合）
    #    全网格（4 点，avg 2.0）上 blocked > avg → 仅 (850, 0) / (850, 1 000)（blocked 3 / 3）
    where_blocked_gt = MetricCompare("lmkd_blocked_steps", ">", MetricAggregate("avg", "lmkd_blocked_steps"))
    where_blocked_ge = MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("avg", "lmkd_blocked_steps"))
    full_gt = res.filter_grid(where_blocked_gt)
    assert _ids(full_gt.points) == (id(pts[2]), id(pts[3]))
    assert full_gt.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert full_gt.values("lmkd_blocked_steps") == [3, 3]
    assert _ids(blocked_ge.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    # 子集 criteria={TIMEOUT: 1000}：(800, 1000) blocked 2 / (850, 1000) blocked 3，avg = 2.5
    #   → >= 2.5 只剩 (850, 1000)（全网格 avg 2.0 时 (800, 1000) 的 2 也会入选，说明基准确实换了）
    timed = res.filter_grid(where_blocked_ge, criteria={TIMEOUT: 1000})
    assert _ids(timed.points) == (id(pts[3]),)
    assert timed.axis_values == {MIN_ADJ: (850,), TIMEOUT: (1_000,)}
    assert _cp_params(timed) == [(850, 1_000)]
    assert timed.values("lmkd_blocked_steps") == [3]
    #   > 2.5 同样只剩 (850, 1000)
    timed_gt = res.filter_grid(where_blocked_gt, criteria={TIMEOUT: 1000})
    assert _ids(timed_gt.points) == (id(pts[3]),)
    assert timed_gt.axis_values == {MIN_ADJ: (850,), TIMEOUT: (1_000,)}
    assert _cp_params(timed_gt) == [(850, 1_000)]
    # 子集 criteria={TIMEOUT: 0}：(800, 0) blocked 0 / (850, 0) blocked 3，avg = 1.5
    #   → >= 1.5 只剩 (850, 0)
    zero_wait = res.filter_grid(where_blocked_ge, criteria={TIMEOUT: 0})
    assert _ids(zero_wait.points) == (id(pts[2]),)
    assert zero_wait.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0,)}
    assert _cp_params(zero_wait) == [(850, 0)]
    assert zero_wait.values("lmkd_blocked_steps") == [3]
    # 只给轴条件 + 空 where → 等价 subset
    only_criteria = res.filter_grid(None, criteria={MIN_ADJ: 850})
    assert _ids(only_criteria.points) == (id(pts[2]), id(pts[3]))
    assert only_criteria.values("lmkd_kills") == [1, 1]

    # 8) 空结果文案（整机 what-if 用「当前子网格共 N 个点」，子集按子集点数）
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("lmkd_kills", ">", MetricAggregate("max", "lmkd_kills"))))
        == "按指标条件 lmkd_kills > max(lmkd_kills) 过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", MetricAggregate("max", "lmkd_blocked_steps")),
                criteria={MIN_ADJ: 850},
            )
        )
        == "按指标条件 lmkd_blocked_steps > max(lmkd_blocked_steps) 过滤后没有任何点（当前子网格共 2 个点）"
    )
    # 9) 未知指标 / 聚合节点直接当条件被拒 / 空条件
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("avg", "no_such_metric"))))
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricAggregate("avg", "lmkd_kills")))
        == "聚合节点 avg(lmkd_kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    # 10) 原网格不变
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1_000), (850, 0), (850, 1_000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _ct_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    R = rep.rows
    GP = rep.grid.points

    # DI：lmkd_kills [2, 2, 1]：sum 5 / avg 5/3 ≈ 1.6667 / min 1 / max 2
    # 11) lmkd_kills > avg(lmkd_kills) → 行 0 / 行 1
    rk_high = rep.filter_grid(MetricCompare("lmkd_kills", ">", MetricAggregate("avg", "lmkd_kills")))
    assert isinstance(rk_high, MemcgGlobalCostBenefitReport) and rk_high is not rep
    assert len(rk_high) == 2
    assert _ids(rk_high.rows) == (id(R[0]), id(R[1]))
    assert _ids(rk_high.grid.points) == (id(GP[0]), id(GP[1]))
    assert rk_high.lmkd_kill_timeout_ms == (0, 1_000)
    assert rk_high.low_kb == (500,)
    assert rk_high.protect_low == (True,)
    assert [r.lmkd_kills for r in rk_high.rows] == [2, 2]
    assert rk_high.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1_000)}

    # 12) lmkd_blocked_steps [0, 2, 3]：sum 5 / avg 5/3 ≈ 1.6667；> avg → 行 1 / 行 2（2 与 3 都 > 5/3）；>= avg → 行 1 / 行 2
    blk_high = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">", MetricAggregate("avg", "lmkd_blocked_steps"))
    )
    assert len(blk_high) == 2
    assert _ids(blk_high.rows) == (id(R[1]), id(R[2]))
    assert _ids(blk_high.grid.points) == (id(GP[1]), id(GP[2]))
    assert blk_high.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert blk_high.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000, 2_000)}
    assert [r.lmkd_blocked_steps for r in blk_high.rows] == [2, 3]
    blk_ge = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("avg", "lmkd_blocked_steps"))
    )
    assert _ids(blk_ge.rows) == (id(R[1]), id(R[2]))
    assert _ids(blk_ge.grid.points) == (id(GP[1]), id(GP[2]))
    assert blk_ge.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert [r.lmkd_blocked_steps for r in blk_ge.rows] == [2, 3]

    # 13) lmkd_blocked_kill_timeout [0, 2, 3]：>= max → 行 2；lmkd_kills == min → 行 2
    timeout_max = rep.filter_grid(
        MetricCompare("lmkd_blocked_kill_timeout", ">=", MetricAggregate("max", "lmkd_blocked_kill_timeout"))
    )
    assert len(timeout_max) == 1
    assert _ids(timeout_max.rows) == (id(R[2]),)
    assert timeout_max.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_kill_timeout for r in timeout_max.rows] == [3]
    kills_min = rep.filter_grid(MetricCompare("lmkd_kills", "==", MetricAggregate("min", "lmkd_kills")))
    assert len(kills_min) == 1
    assert _ids(kills_min.rows) == (id(R[2]),)
    assert kills_min.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_kills for r in kills_min.rows] == [1]

    # 14) all(lmkd_kills >= avg(lmkd_kills), lmkd_blocked_steps <= avg(lmkd_blocked_steps)) → 仅行 0
    combo_rows = rep.filter_grid(
        {
            "all": [
                MetricCompare("lmkd_kills", ">=", MetricAggregate("avg", "lmkd_kills")),
                MetricCompare("lmkd_blocked_steps", "<=", MetricAggregate("avg", "lmkd_blocked_steps")),
            ]
        }
    )
    assert len(combo_rows) == 1
    assert _ids(combo_rows.rows) == (id(R[0]),)
    assert _ids(combo_rows.grid.points) == (id(GP[0]),)
    assert combo_rows.lmkd_kill_timeout_ms == (0,)
    assert combo_rows.low_kb == (500,) and combo_rows.protect_low == (True,)
    assert combo_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0,)}
    assert [r.lmkd_kills for r in combo_rows.rows] == [2]
    assert [r.lmkd_blocked_steps for r in combo_rows.rows] == [0]

    # 15) count(lmkd_blocked_steps) == 3 → 全 3 行
    counted_rows = rep.filter_grid(MetricCompare(MetricAggregate("count", "lmkd_blocked_steps"), "==", 3))
    assert len(counted_rows) == 3
    assert _ids(counted_rows.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert counted_rows.lmkd_kill_timeout_ms == (0, 1_000, 2_000)

    # 16) 链式：子报告（行 1 / 行 2，blocked 2 / 3）上再聚合 → avg = 2.5 → blocked >= 2.5 → 仅行 2
    gap_rows = rep.filter_grid(("lmkd_blocked_steps", ">=", 2))
    assert len(gap_rows) == 2
    assert _ids(gap_rows.rows) == (id(R[1]), id(R[2]))
    assert gap_rows.lmkd_kill_timeout_ms == (1_000, 2_000)
    chained = gap_rows.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("avg", "lmkd_blocked_steps"))
    )
    assert chained is not gap_rows
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[2]),)
    assert _ids(chained.grid.points) == (id(GP[2]),)
    assert chained.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in chained.rows] == [3]

    # 17) 空结果文案（原报告 3 行 / 单行子报告 1 行）
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("lmkd_kills", ">", MetricAggregate("max", "lmkd_kills"))))
        == "按指标条件 lmkd_kills > max(lmkd_kills) 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(
            lambda: chained.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", MetricAggregate("avg", "lmkd_blocked_steps"))
            )
        )
        == "按指标条件 lmkd_blocked_steps > avg(lmkd_blocked_steps) 过滤后没有任何行（当前子报告共 1 行）"
    )

    # 18) 报错：未知指标 / 不在行摘要的指标 / 聚合节点直接当条件被拒 / 空条件
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("avg", "bogus"))))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("avg", "first_under_min_step"))))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricAggregate("avg", "lmkd_kills")))
        == "聚合节点 avg(lmkd_kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: rep.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )

    # 19) 原报告不变
    assert len(rep) == 3
    assert _ids(rep.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
