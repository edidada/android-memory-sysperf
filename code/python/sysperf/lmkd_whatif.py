"""LMKD 参数联合 what-if 扫描（`ro.lmk.*` × PSI 反压阈值 → 指标表 / 主效应 / 交互表）。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md` 第 7.8 节、`knowledge/02-lmkd-psi.md` 第 4.4 节。

单参数 what-if（一次只改一个字段、回放一次 `MemorySimulator`）只能看到“主效应”；调 lmkd 参数时更常见的问题是
“两个参数一起改会怎样”：例如把 `ro.lmk.thrashing_limit` 调低、同时把 PSI 反压阈值也调低，谁先让策略杀进程？
反压提前回收把 direct 步摊平以后，thrashing 门槛还有没有机会触发？本模块把这类问题做成可单测的笛卡尔积扫描：

- 轴（axis）是「参数名 → 取值序列」，支持八种写法：
  - `ro.lmk.<属性>`（`lmkd_props.PROPERTY_SPECS` 的 18 个属性名，经 `FIELD_TO_PROPERTY` 归一成 `lmkd.<字段>`）；
  - `lmkd.<LmkdConfig 字段>`（如 `lmkd.thrashing_limit`、`lmkd.lowmem_min_oom_score`）；
  - `backpressure.<PsiBackpressureConfig 字段>`：`some_threshold / full_threshold / target_margin_kb` 以及反压换出代价系数 `swap_cost_some_per_mb / compress_ms_per_mb`；
  - `swap_cost.<SwapCostConfig 字段>`：全部换出代价模型 `swap_cost_some_per_mb / compress_ms_per_mb / scope`（`scope ∈ {"all", "backpressure"}`，见 knowledge/12 7.10 节）；
  - `sim.<SimConfig 标量数值字段>`：`zram_limit_kb / compress_ratio / low_watermark_kb / min_watermark_kb / mem_total_kb / swap_total_kb / kill_timeout_ms / reclaim_adj_threshold / psi_kill_level / direct_reclaim_step_ms / refault_kb_per_step`（见 knowledge/12 7.11 节；嵌套配置 `lmkd / psi / psi_backpressure / refault / swap_cost / swap_in / swap_in_heat`、bool 与字符串字段不可作轴）；
  - `swap_in.<SwapInConfig 字段>`：zram 换入缺页模型 `page_kb / fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb`（见 knowledge/12 7.13、7.14 节）；
  - `swap_in_heat.<SwapInHeatConfig 字段>`：按访问热度的换入率模型 `decay / fault_rate`（见 knowledge/12 7.17、7.18 节；要扫 `swap_in_heat.*` 轴必须同时设置 `base.swap_in_heat` 与 `base.swap_in`，且 `steps` 用三元组 `(ts_ms, alloc_kb, accesses)` 带访问事件，否则热度模式没有访问可换入）；
  - `zram_compress.<ZramCompressConfig 字段>`：zram 非线性压缩 / 解压耗时模型 `compress_ms_per_mb / incompressible_ms_per_mb / decompress_ms_per_mb / copy_ms_per_mb / order / some_per_compress_ms`（见 knowledge/12 7.19、7.20、7.21 节；`order ∈ {"adj", "cost"}`，`some_per_compress_ms` 是压缩 CPU 反馈到 some 的系数，要扫 `zram_compress.*` 轴必须设置 `base.zram_compress`，否则抛 `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`）。
- `run_grid(base, processes_factory, steps, axes, *, free_kb=None, max_points=256)` 对每个组合：
  `make_config` → 新建 `MemorySimulator`（进程由 `processes_factory()` 每次重新构造）→ `run(steps)` →
  收集 `summary()` 与出现 kill 的步序号（`steps` 每步是 `(ts_ms, alloc_kb)` 二元组，或
  `(ts_ms, alloc_kb, accesses)` 三元组——7.18 节，访问事件原样透传给 `step(..., accesses=...)`）；
- `WhatIfResult` 提供 `find` / `values` / `best` / `marginal`（单轴均值 = 主效应）/ `pivot`（两轴交叉表 = 交互）/
  `pivot3`（三轴交叉表）/ `pivot_n`（通用 N 轴交叉表）/ `pareto`（多指标帕累托前沿）/ `score`（多指标 min–max 归一化
  加权评分排名）/ `rows`；这些查询方法的实现全部委托给公共模块 `whatif_query.py`（与 `memcg_whatif.MemcgWhatIfResult`
  共用同一份实现，见 knowledge/12 7.15 节）。
  7.42 另有 `filter_grid(where)`：按 `values()` 口径的派生指标过滤子网格（复用只读过滤层 `memcg_global_filter`，
  返回新 `WhatIfResult`，`axis_values` 收窄、点复用；见 knowledge/04 4.27 节）；7.43 起 `where` 支持
  `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` 与 `MetricAll` / `MetricAny` / `MetricNot` 的布尔组合
  嵌套（见 knowledge/04 4.28 节）；7.44 起另有 `top_grid(metric, n, *, maximize=False)`：按单个数值指标稳定
  排序取前 N 名的子网格（`points` 按排名顺序复用、`axis_values` 收窄；委托 `whatif_query.top_points`，
  见 knowledge/04 4.29 节）。；7.46 另有 `top_grid_multi(metrics, n, *, maximize=())`（多指标字典序 Top-N）与 `top_grid_by(group_by, metric, n, *, maximize=False)`（按轴分组每组 Top-N），见 knowledge/04 4.31 节）。

约束（都会抛 `ValueError`，信息里带出错的轴或组合）：
- `axes` 不能为空；每个轴的取值不能为空；轴名归一后不能重复；总点数不能超过 `max_points`（默认 256）；
- 用 `lmkd.*` / `ro.lmk.*` 轴要求 `base.lmkd` 已设置（扫描只在策略模式下有意义）；
- 用 `backpressure.*` 轴要求 `base.psi_backpressure` 已设置（且 `base.psi` 非 None，由 `MemorySimulator` 校验）；
- 用 `swap_cost.*` 轴要求 `base.swap_cost` 已设置（`SwapCostConfig`，同样要求 `base.psi` 非 None）；
- 用 `swap_in.*` 轴要求 `base.swap_in` 已设置（`SwapInConfig`；取值合法性与 `cost_some_per_mb > 0` 需要 `psi` 由 `MemorySimulator` 校验）；
- 用 `swap_in_heat.*` 轴要求 `base.swap_in_heat` 已设置（`SwapInHeatConfig`；`swap_in_heat` 本身还要求 `base.swap_in` 非 None，由 `MemorySimulator` 校验）；
- 用 `zram_compress.*` 轴要求 `base.zram_compress` 已设置（`ZramCompressConfig`；`order` 与五个系数的合法性由 `MemorySimulator` 构造时经 `validate_zram_compress_config` 校验；扫 `zram_compress.some_per_compress_ms > 0` 时还要求 `base.psi` 非 None，否则该组合报 `参数组合 {...} 非法: zram_compress.some_per_compress_ms > 0 需要同时启用 psi（...）`）；
- `sim.*` 轴无前提条件（`SimConfig` 字段总有默认值），取值合法性由 `MemorySimulator` 构造时校验；
- 某个组合本身非法（如 `lowmem_min_oom_score=150`、`some_threshold=150`）时，异常信息以
  `参数组合 {...} 非法:` 开头，保留原始 `ValueError` 说明作为 `__cause__`。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, fields, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .lmkd_policy import LmkdConfig
from .lmkd_props import PROPERTY_SPECS
from .memcg_global_filter import (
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
    check_filter_where,
    describe_filter,
    describe_where,
    filter_by_metrics,
    fold_constants,
    narrow_axis_values,
)
from .psi_dynamics import PsiBackpressureConfig
from .reclaim_sim import MemorySimulator, SimConfig, SimProcess
from .swap_cost import SwapCostConfig
from .swapin import SwapInConfig
from .swapin_heat import SwapInHeatConfig
from .zram_compress import ZramCompressConfig
from .whatif_query import (
    best_point,
    find_point,
    format_params,
    marginal as marginal_query,
    pareto as pareto_query,
    pivot as pivot_query,
    pivot3 as pivot3_query,
    pivot_n as pivot_n_query,
    rows as rows_query,
    score as score_query,
    top_points,
    top_points_by_group,
    top_points_multi,
    values as values_query,
)

# 可作为轴的配置类的字段名
LMKD_FIELDS = frozenset(f.name for f in fields(LmkdConfig))
BACKPRESSURE_FIELDS = frozenset(f.name for f in fields(PsiBackpressureConfig))
SWAP_COST_FIELDS = frozenset(f.name for f in fields(SwapCostConfig))
SWAP_IN_FIELDS = frozenset(f.name for f in fields(SwapInConfig))
SWAP_IN_HEAT_FIELDS = frozenset(f.name for f in fields(SwapInHeatConfig))
ZRAM_COMPRESS_FIELDS = frozenset(f.name for f in fields(ZramCompressConfig))
# SimConfig 自身可作为轴的标量数值字段（排除 bool、str 与嵌套配置对象）
SIM_FIELDS = frozenset(
    f.name
    for f in fields(SimConfig)
    if not isinstance(f.default, bool) and isinstance(f.default, (int, float))
)

# 派生指标（不在 summary 里）
DERIVED_METRICS = ("first_kill_step", "kill_steps")

DEFAULT_MAX_POINTS = 256

LMKD_AXIS_PREFIX = "lmkd."
BACKPRESSURE_AXIS_PREFIX = "backpressure."
SWAP_COST_AXIS_PREFIX = "swap_cost."
SIM_AXIS_PREFIX = "sim."
SWAP_IN_AXIS_PREFIX = "swap_in."
SWAP_IN_HEAT_AXIS_PREFIX = "swap_in_heat."
ZRAM_COMPRESS_AXIS_PREFIX = "zram_compress."


def normalize_axis(name: str) -> Tuple[str, str]:
    """把轴名归一成 `(kind, field)`，kind ∈ {"lmkd", "backpressure", "swap_cost", "sim", "swap_in", "swap_in_heat", "zram_compress"}。

    - `ro.lmk.<属性>`（`PROPERTY_SPECS` 内）→ `("lmkd", <LmkdConfig 字段>)`；
    - `lmkd.<字段>` → `("lmkd", <字段>)`（字段必须在 `LmkdConfig` 里）；
    - `backpressure.<字段>` → `("backpressure", <字段>)`（`PsiBackpressureConfig` 字段：some/full 阈值、目标余量、换出代价系数）；
    - `swap_cost.<字段>` → `("swap_cost", <字段>)`（`SwapCostConfig` 字段：两代价系数与 scope）；
    - `sim.<字段>` → `("sim", <字段>)`（`SimConfig` 的标量数值字段，如 `zram_limit_kb` / `compress_ratio` / `low_watermark_kb`）；
    - `swap_in.<字段>` → `("swap_in", <字段>)`（`SwapInConfig` 字段：`page_kb / fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb`）；
    - `swap_in_heat.<字段>` → `("swap_in_heat", <字段>)`（`SwapInHeatConfig` 字段：`decay / fault_rate`，见 knowledge/12 7.18 节）；
    - `zram_compress.<字段>` → `("zram_compress", <字段>)`（`ZramCompressConfig` 字段：`compress_ms_per_mb / incompressible_ms_per_mb / decompress_ms_per_mb / copy_ms_per_mb / order / some_per_compress_ms`，见 knowledge/12 7.20、7.21 节）；
    - 其他写法 → `ValueError`。
    """
    if not isinstance(name, str) or not name:
        raise ValueError(f"轴名必须是非空字符串，收到 {name!r}")
    spec = PROPERTY_SPECS.get(name)
    if spec is not None:
        return "lmkd", spec[0]
    if name.startswith(LMKD_AXIS_PREFIX):
        field = name[len(LMKD_AXIS_PREFIX):]
        if field not in LMKD_FIELDS:
            raise ValueError(f"未知的 LmkdConfig 字段: {name}")
        return "lmkd", field
    if name.startswith(BACKPRESSURE_AXIS_PREFIX):
        field = name[len(BACKPRESSURE_AXIS_PREFIX):]
        if field not in BACKPRESSURE_FIELDS:
            raise ValueError(f"未知的 PsiBackpressureConfig 字段: {name}")
        return "backpressure", field
    if name.startswith(SWAP_COST_AXIS_PREFIX):
        field = name[len(SWAP_COST_AXIS_PREFIX):]
        if field not in SWAP_COST_FIELDS:
            raise ValueError(f"未知的 SwapCostConfig 字段: {name}")
        return "swap_cost", field
    if name.startswith(SWAP_IN_HEAT_AXIS_PREFIX):
        field = name[len(SWAP_IN_HEAT_AXIS_PREFIX):]
        if field not in SWAP_IN_HEAT_FIELDS:
            raise ValueError(f"未知的 SwapInHeatConfig 字段: {name}")
        return "swap_in_heat", field
    if name.startswith(SWAP_IN_AXIS_PREFIX):
        field = name[len(SWAP_IN_AXIS_PREFIX):]
        if field not in SWAP_IN_FIELDS:
            raise ValueError(f"未知的 SwapInConfig 字段: {name}")
        return "swap_in", field
    if name.startswith(SIM_AXIS_PREFIX):
        field = name[len(SIM_AXIS_PREFIX):]
        if field not in SIM_FIELDS:
            raise ValueError(f"未知的 SimConfig 轴字段: {name}")
        return "sim", field
    if name.startswith(ZRAM_COMPRESS_AXIS_PREFIX):
        field = name[len(ZRAM_COMPRESS_AXIS_PREFIX):]
        if field not in ZRAM_COMPRESS_FIELDS:
            raise ValueError(f"未知的 ZramCompressConfig 字段: {name}")
        return "zram_compress", field
    raise ValueError(
        f"无法识别的轴名 {name!r}（支持 ro.lmk.* 属性、lmkd.<LmkdConfig 字段>、backpressure.<字段>、swap_cost.<字段>、sim.<字段>、swap_in.<字段>、swap_in_heat.<字段>、zram_compress.<字段>）"
    )


def canonical_axis_name(name: str) -> str:
    """轴名的规范写法：`lmkd.<字段>` / `backpressure.<字段>` / `swap_cost.<字段>` / `sim.<字段>` / `swap_in.<字段>` / `swap_in_heat.<字段>` / `zram_compress.<字段>`（`ro.lmk.*` 会被映射成 `lmkd.<字段>`）。"""
    kind, field = normalize_axis(name)
    return f"{kind}.{field}"


def make_config(base: SimConfig, params: Dict[str, Any]) -> SimConfig:
    """按 `params`（轴名 → 值）替换 `base` 得到新配置，`base`（frozen）不被修改。

    `lmkd.*` / `ro.lmk.*` 轴要求 `base.lmkd` 非 None，`backpressure.*` 轴要求 `base.psi_backpressure`
    非 None，`swap_cost.*` 轴要求 `base.swap_cost` 非 None，`swap_in.*` 轴要求 `base.swap_in` 非 None，
    `swap_in_heat.*` 轴要求 `base.swap_in_heat` 非 None，`zram_compress.*` 轴要求 `base.zram_compress` 非 None，
    否则 `ValueError`；`sim.*` 轴直接替换
    `SimConfig` 自身字段、无前提条件。`LmkdConfig` 的字段校验在 `replace` 时立即触发；
    `PsiBackpressureConfig` / `SwapCostConfig` / `SwapInConfig` / `SwapInHeatConfig` / `ZramCompressConfig` 与 `SimConfig` 的取值校验在构造
    `MemorySimulator` 时触发（`_validate_config` / `validate_backpressure_config` / `validate_swap_cost_config` /
    `validate_swap_in_config` / `validate_swap_in_heat_config` / `validate_zram_compress_config`）。
    """
    sim_updates: Dict[str, Any] = {}
    lmkd_updates: Dict[str, Any] = {}
    bp_updates: Dict[str, Any] = {}
    swap_cost_updates: Dict[str, Any] = {}
    swap_in_updates: Dict[str, Any] = {}
    swap_in_heat_updates: Dict[str, Any] = {}
    zram_compress_updates: Dict[str, Any] = {}
    for name, value in params.items():
        kind, field = normalize_axis(name)
        if kind == "lmkd":
            lmkd_updates[field] = value
        elif kind == "backpressure":
            bp_updates[field] = value
        elif kind == "swap_cost":
            swap_cost_updates[field] = value
        elif kind == "swap_in":
            swap_in_updates[field] = value
        elif kind == "swap_in_heat":
            swap_in_heat_updates[field] = value
        elif kind == "zram_compress":
            zram_compress_updates[field] = value
        else:
            sim_updates[field] = value
    cfg = base
    if sim_updates:
        cfg = replace(cfg, **sim_updates)
    if lmkd_updates:
        if cfg.lmkd is None:
            raise ValueError("lmkd.* / ro.lmk.* 轴需要 base 配置已设置 lmkd（LmkdConfig）")
        cfg = replace(cfg, lmkd=replace(cfg.lmkd, **lmkd_updates))
    if bp_updates:
        if cfg.psi_backpressure is None:
            raise ValueError(
                "backpressure.* 轴需要 base 配置已设置 psi_backpressure（PsiBackpressureConfig）"
            )
        cfg = replace(cfg, psi_backpressure=replace(cfg.psi_backpressure, **bp_updates))
    if swap_cost_updates:
        if cfg.swap_cost is None:
            raise ValueError("swap_cost.* 轴需要 base 配置已设置 swap_cost（SwapCostConfig）")
        cfg = replace(cfg, swap_cost=replace(cfg.swap_cost, **swap_cost_updates))
    if swap_in_updates:
        if cfg.swap_in is None:
            raise ValueError("swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）")
        cfg = replace(cfg, swap_in=replace(cfg.swap_in, **swap_in_updates))
    if swap_in_heat_updates:
        if cfg.swap_in_heat is None:
            raise ValueError(
                "swap_in_heat.* 轴需要 base 配置已设置 swap_in_heat（SwapInHeatConfig）"
            )
        cfg = replace(cfg, swap_in_heat=replace(cfg.swap_in_heat, **swap_in_heat_updates))
    if zram_compress_updates:
        if cfg.zram_compress is None:
            raise ValueError(
                "zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）"
            )
        cfg = replace(
            cfg, zram_compress=replace(cfg.zram_compress, **zram_compress_updates)
        )
    return cfg


@dataclass(frozen=True)
class WhatIfPoint:
    """网格里的一个参数组合及其回放结果。"""

    params: Dict[str, Any]  # 规范轴名 → 本点取值
    summary: Dict[str, Any]  # MemorySimulator.summary() 原样结果
    kill_steps: Tuple[int, ...] = ()  # 出现 kill（任一 KillEvent）的步序号（1-based）

    @property
    def first_kill_step(self) -> Optional[int]:
        """首次出现 kill 的步序号（1-based）；整段回放没有 kill 为 None。"""
        return self.kill_steps[0] if self.kill_steps else None


def metric_value(point: WhatIfPoint, name: str) -> Any:
    """取指标值：`summary()` 字段名，或派生指标 `first_kill_step` / `kill_steps`（后者为出现 kill 的步数）。"""
    if name == "first_kill_step":
        return point.first_kill_step
    if name == "kill_steps":
        return len(point.kill_steps)
    if name in point.summary:
        return point.summary[name]
    raise ValueError(f"未知指标 {name!r}（可用 summary 字段、first_kill_step、kill_steps）")


@dataclass(frozen=True)
class WhatIfResult:
    """`run_grid` 的返回值：轴定义 + 每个组合的点 + 若干汇总查询（实现委托 `whatif_query.py` 公共层）。"""

    axis_names: Tuple[str, ...]
    axis_values: Dict[str, Tuple[Any, ...]]
    points: Tuple[WhatIfPoint, ...]

    def __len__(self) -> int:
        return len(self.points)

    def find(self, params: Dict[str, Any]) -> WhatIfPoint:
        """按参数查唯一的点（可只给部分轴；支持 `ro.lmk.*` 写法）。

        - 给了不属于本网格的轴 → `ValueError`；
        - 没有点匹配 → `KeyError`；
        - 匹配到多个点（部分匹配不唯一）→ `ValueError`，提示补全剩余轴。
        """
        return find_point(
            self.points, self.axis_names, params, canonicalize=canonical_axis_name
        )

    def values(self, metric: Any) -> List[Any]:
        """按 `points` 顺序列出各点的指标值（见 `metric_value`）。

        7.67：`metric` 还可传排序键表达式节点（十类，可任意嵌套，如 `avg_by(组轴, 指标)`、`kills - avg_by(组轴, 指标)`），
        委托 `whatif_query.values`：节点经 `_normalize_rank_key` + `_metric_column` 在整个 `points` 上取整列（折成指标名 →
        原始值、折成数值常量 → 每点同值、其余经 `sort_key_values` 得 `float` 列，`axis_getter` 用默认 `point_axis`）；
        指标名字符串走旧口径，报错文案逐字不变。
        """
        return values_query(self.points, metric, metric_value=metric_value)

    def best(self, metric: Any, *, minimize: bool = True) -> WhatIfPoint:
        """按数值指标找最优（最小 / 最大）的点；指标为 None 或非数值时 `ValueError`（并列取先出现的点）。

        7.66：`metric` 还可传排序键表达式节点（十类，可任意嵌套，如 `avg_by(组轴, 指标)`、`kills - avg_by(组轴, 指标)`、
        `quantile(...)`），委托 `whatif_query.best_point`：表达式先在整个 `points` 上经 `sort_key_values` 求一条逐点数值列再
        比较（`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
        """
        return best_point(
            self.points, metric, minimize=minimize, metric_value=metric_value
        )

    def marginal(self, axis: str, metric: Any) -> Dict[Any, float]:
        """单轴主效应：该轴每个取值下指标的算术均值（在其余所有轴的取值上平均）。

        7.67：`metric` 还可传排序键表达式节点（十类，可任意嵌套）：委托 `whatif_query.marginal`，先校验轴，再在整张
        `points` 上取节点列后逐点 `numeric_metric` 分桶求均值（`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，
        报错文案逐字不变。
        """
        return marginal_query(
            self.axis_names,
            self.axis_values,
            self.points,
            axis,
            metric,
            canonicalize=canonical_axis_name,
            metric_value=metric_value,
        )

    def pivot(self, axis_a: str, axis_b: str, metric: Any) -> Dict[Tuple[Any, Any], float]:
        """两轴交互表：`(axis_a 取值, axis_b 取值) → 指标均值`（按 `axis_values` 的顺序展开）。

        7.67：`metric` 还可传排序键表达式节点（委托 `whatif_query.pivot`：先校验两轴不同，再在整张 `points` 上取节点列后
        逐格求均值；`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
        """
        return pivot_query(
            self.axis_names,
            self.axis_values,
            self.points,
            axis_a,
            axis_b,
            metric,
            canonicalize=canonical_axis_name,
            metric_value=metric_value,
        )

    def pivot3(
        self, axis_a: str, axis_b: str, axis_c: str, metric: Any
    ) -> Dict[Tuple[Any, Any, Any], float]:
        """三轴交叉表：`(a 取值, b 取值, c 取值) → 指标均值`（其余轴取均值；键按 `axis_values` 顺序展开）。

        7.67：`metric` 还可传排序键表达式节点（委托 `whatif_query.pivot3`：先校验三轴互不相同，再在整张 `points` 上取
        节点列后逐格求均值；`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
        """
        return pivot3_query(
            self.axis_names,
            self.axis_values,
            self.points,
            axis_a,
            axis_b,
            axis_c,
            metric,
            canonicalize=canonical_axis_name,
            metric_value=metric_value,
        )

    def pivot_n(
        self, axes: Sequence[str], metric: Any
    ) -> Dict[Tuple[Any, ...], float]:
        """通用 N 轴交叉表：`(a 取值, …, n 取值) → 指标均值`（未选中的轴取均值；键按 `axis_values` 顺序展开）。

        `axes` 为非空轴名序列（1 个轴等价 `marginal`、2 个等价 `pivot`、3 个等价 `pivot3`）；轴须属于本网格且
        归一后不重复，否则 `ValueError`；未知指标 / 非数值指标同样 `ValueError`。

        7.67：`metric` 还可传排序键表达式节点（`axes` 校验之后委托 `whatif_query.pivot_n` 的 `_pivot_cells`：在整张
        `points` 上取节点列后逐格求均值；`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
        """
        return pivot_n_query(
            self.axis_names,
            self.axis_values,
            self.points,
            axes,
            metric,
            canonicalize=canonical_axis_name,
            metric_value=metric_value,
        )

    def pareto(
        self, metrics: Any, *, maximize: Any = ()
    ) -> List[WhatIfPoint]:
        """多指标帕累托前沿（默认所有指标越小越好，`maximize` 里的指标越大越好），保持网格顺序。

        支配定义与 `memcg_whatif.MemcgWhatIfResult.pareto` 一致（同一份公开实现）：`a` 支配 `b` ⇔ 对每个指标
        `a` 都不差于 `b` 且至少一个指标严格更优；指标向量完全相同的点只保留网格里最先出现的那个。
        `metrics` 为空、`maximize` 含不在 `metrics` 里的指标、指标未知或为 None → `ValueError`。

        7.66：`metrics` 每项与 `maximize` 每项还可为排序键表达式节点（十类，可任意嵌套，如 `avg_by(组轴, 指标)`）：委托
        `whatif_query.pareto`，先经 `_normalize_rank_key` / `_maximize_key_set` 归一（`maximize` 可直接传单个节点；折成指标名的节点走
        指标名口径，折成数值常量的节点每点同值，其余节点经 `sort_key_values` 在整个 `points` 上求一条逐点数值列，默认
        `axis_getter = point_axis`）；指标名字符串走旧路径，报错文案逐字不变。
        """
        return pareto_query(
            self.points, metrics, maximize=maximize, metric_value=metric_value
        )

    def score(
        self,
        weights: Mapping[Any, float],
        *,
        maximize: Any = (),
    ) -> List[Tuple[WhatIfPoint, float]]:
        """多指标加权评分：每个指标先在网格内做 min–max 归一化到 `[0, 1]`，再按 `weights` 加权求和。

        - 默认所有指标「越小越好」：`norm = (x − min) / (max − min)`；列在 `maximize` 里的指标
          「越大越好」：`norm = (max − x) / (max − min)`；某指标在所有点上取值相同（`max == min`）→ `norm = 0.0`；
        - 得分越小越好：`score = round(Σ weight × norm, 6)`；返回 `[(point, score), ...]`，按 score 升序
          （稳定排序，并列保持网格顺序）；
        - 校验：`weights` 为空、权重非数值 / 为负、`maximize` 含不在 `weights` 里的指标、指标未知或指标在
          某点为 `None`（如无 kill 时的 `first_kill_step`）→ `ValueError`。

        7.66：`weights` 的键与 `maximize` 每项还可为排序键表达式节点（如 `avg_by(组轴, 指标)`；节点可哈希直接作键），委托
        `whatif_query.score`：归一后重复的权重键报 `weights 含有重复指标 ...`，`maximize` 可直接传单个节点；节点经
        `sort_key_values` 在整个 `points` 上求逐点数值列，其余打分规则与文案不变。
        """
        return score_query(
            self.points, weights, maximize=maximize, metric_value=metric_value
        )

    def rows(self, metrics: Sequence[Any]) -> List[Dict[str, Any]]:
        """展开成表格行：每行 = 各轴取值 + 指定指标（按 `points` 顺序）。

        7.67：`metrics` 每项还可为排序键表达式节点（十类，可任意嵌套）：委托 `whatif_query.rows`，含节点时逐列在整张
        `points` 上取整列再拼行，表达式列名（字典键）是归一后的指标名或 `describe_sort_key` 文本；全部是指标名时走旧行
        循环，报错时机与文案逐字不变。
        """
        return rows_query(self.points, metrics, metric_value=metric_value)

    def filter_grid(self, where: Any = None) -> "WhatIfResult":
        """按派生指标过滤出子网格（7.42；7.43 支持 all / any / not 布尔组合与嵌套）。

        - `where`：派生指标条件，写法与 `memcg_global_filter` 相同（`MetricWhere(metric, op, value)`，本模块亦导出
          同一 `MetricWhere` 与 `MetricAll / MetricAny / MetricNot`；三元组 `(metric, op, value)` / 映射
          `{"metric", "op", "value"}` / 布尔映射 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` / 它们的任意
          可迭代序列，序列是隐式 AND、保序短路）；运算符 ∈ `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`；
          入口校验用 `check_filter_expr`（嵌套层数上限 `FILTER_MAX_DEPTH = 32`）；
        - 指标名与 `values()` 同口径（`metric_value`：`MemorySimulator.summary()` 字段如 `kills` / `lmkd_kills` /
          `reclaimed_file_kb` / `backpressure_steps` / `psi_peak_some_avg10`，或派生指标 `first_kill_step` /
          `kill_steps`）；未知指标报 `未知指标 '...'（可用 summary 字段、first_kill_step、kill_steps）`；
        - `where` 为空（`None` / 空序列 / 空迭代器）→ `ValueError("filter_grid 至少需要一个指标条件（where）")`；
        - 返回**新的** `WhatIfResult`：`axis_names` 原样保留；`axis_values` 按保留点收窄为该轴实际出现过的取值
          （仍按原 `axis_values` 顺序，不删轴）；`points` 保持原网格顺序并复用不可变点对象；原结果不被修改；
        - 过滤后没有任何点 → `ValueError`：`按指标条件 kills >= 1 且 backpressure_steps >= 1 过滤后没有任何点（当前网格共 4 个点）`
          （布尔组合用 `memcg_global_filter.describe_filter` 格式化，如 `kills >= 1 或 backpressure_steps >= 1`、
          `非(kills >= 1)`）；`None` / `bool` / 不可比较类型的报错文案见 `memcg_global_filter.metric_matches`；
        - 子网格上 `find / values / best / marginal / pivot / pivot_n / pareto / score / rows` 照常可用。
        """
        expr = check_filter_expr(where)
        kept = filter_by_metrics(self.points, expr, metric_getter=metric_value)
        if not kept:
            raise ValueError(
                f"按指标条件 {describe_filter(expr)} 过滤后没有任何点（当前网格共 {len(self.points)} 个点）"
            )
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return WhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    def top_grid(self, metric: Any, n: int, *, maximize: bool = False) -> "WhatIfResult":
        """按单个数值指标排序取前 N 名的子网格（7.44，闭合 7.43 报告 §6 遗留「`filter_grid` 无排序 Top-N」）。

        - `metric`：指标名，口径同 `values()` / `best(metric)`（`metric_value`：`MemorySimulator.summary()` 字段如
          `kills` / `lmkd_kills` / `reclaimed_file_kb` / `backpressure_steps` / `free_kb`，或派生指标 `first_kill_step` /
          `kill_steps`）；未知指标报 `未知指标 '...'（可用 summary 字段、first_kill_step、kill_steps）`；
        - `n`：取前几名，必须是 `>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于点数时
          返回全部点的全排序（不报错）；
        - `maximize`：默认 `False` 越小越好（与 `best(minimize=True)` / `pareto` / `score` 同一默认方向），
          `True` 越大越好；非 bool 报 `maximize 必须是 bool，得到 ...`；`metric` 非空字符串校验同口径
          （`metric 必须是非空字符串，得到 ...`）；
        - 取值口径：某点为 `None`（如无 kill 时的 `first_kill_step`）报
          `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与 `best` 逐字一致）；非数值报
          `指标 '...' 不是数值: ...`；`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`；
        - 稳定排序：取值并列时保持原网格顺序；返回**新的** `WhatIfResult`：`points` 按**排名顺序**（最优在前）复用
          原不可变点对象、`axis_names` 原样保留、`axis_values` 按保留点收窄（仍按原顺序、不删轴）；原结果不被修改；
        - 常与 `filter_grid` 连用（先布尔过滤再排序取头部）；子网格上 `find / values / best / marginal / pivot /
          pivot_n / pareto / score / rows / filter_grid / top_grid` 照常可用。实现委托 `whatif_query.top_points`。

        7.65：`metric` 还可传排序键表达式节点（`memcg_global_filter` 的十类节点：`MetricBinary` / `MetricCall` / `MetricNeg` 与七类聚合节点
        `MetricAggregate` / `MetricQuantile` / `MetricWeighted` / `MetricGroupAggregate` / `MetricGroupQuantile` /
        `MetricGroupWeightedQuantile` / `MetricGroupWeighted`，可任意嵌套，如 `avg_by("backpressure.some_threshold", "kills") - "kills"`）；
        表达式键在**整个候选点集** `self.points` 上求值（聚合 / 分组 / 嵌套聚合基准是全部点，分组轴读 `point.params[轴名]`），
        折成指标名的节点（`kills + 0`）与直接传指标名同序、折成常量的节点（`kills - kills` → `0.0`）每点同值稳定保序；
        表达式键报错主语是归一后的指标名或表达式描述（`avg_by(g, kills)`、`(kills - avg_by(g, kills))`、`0.0`），旧指标名文案逐字不变。
        """
        ranked = top_points(
            self.points, metric, n, maximize=maximize, metric_value=metric_value
        )
        kept = tuple(point for point, _value in ranked)
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return WhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )


    # ---------- 7.46：多指标字典序 Top-N 与按轴分组每组 Top-N（top_grid 的排序侧增强） ----------
    def top_grid_multi(
        self, metrics: Any, n: int, *, maximize: Any = ()
    ) -> "WhatIfResult":
        """按多个数值指标做字典序排序取前 N 名的子网格（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 单指标无多指标字典序」）。

        - `metrics`：非空指标名序列（字典序：先比第 1 个，相等再比下一个），每个指标口径同 `top_grid(metric, ...)`
          （`metric_value`：`MemorySimulator.summary()` 字段如 `kills` / `lmkd_kills` / `reclaimed_file_kb` /
          `backpressure_steps` / `free_kb`，或派生指标 `first_kill_step` / `kill_steps`；未知指标报
          `未知指标 '...'（可用 summary 字段、first_kill_step、kill_steps）`）；传单个字符串（如 `"kills"`）报
          `metrics 必须是指标名序列（如 ['kills']），不能只传一个字符串 'kills'`；空序列报 `metrics 不能为空`；
          某项不是非空字符串报 `metrics 里的每个指标名必须是非空字符串，得到 ...`；重复指标报 `metrics 不能有重复指标 '...'`；
        - `maximize`：指标名序列或单个指标名（默认 `()` = 全部越小越好；与 `pareto` / `score` 同一约定），列在其中的
          指标越大越好；非序列 / 含 bool 等报 `maximize 必须是指标名序列或单个指标名，得到 ...`，某项不是非空字符串
          报 `maximize 里的每个指标名必须是非空字符串，得到 ...`，含不在 `metrics` 里的指标报
          `maximize 含有不在 metrics 中的指标: '...'`；
        - `n`：`>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于点数时返回全部点的全排序；
        - 校验顺序：`metrics` → `maximize` → `n` → `points` 不能为空；取值 `None` / `NaN` / 非数值 / 未知指标报错口径同 `top_grid`；
        - 并列稳定：整个指标向量完全并列时保持原网格顺序；返回**新的** `WhatIfResult`：`points` 按**排名顺序**复用原
          不可变点对象、`axis_names` 保留、`axis_values` 按保留点收窄（仍按原顺序、不删轴）；原结果不被修改；单指标且
          `maximize=()` 时与 `top_grid(metric, n, maximize=False)` 同序。实现委托 `whatif_query.top_points_multi`
          （见 knowledge/04 4.31 节）。

        7.65：`metrics` 每项还可为排序键表达式节点（与 `top_grid` 同一口径，整列在整个 `self.points` 上求值），`maximize` 每项同理
        且可直接传单个节点（如 `maximize=[avg_by("backpressure.some_threshold", "kills")]`）；节点先归一，折成指标名 / 常量的节点与
        同值字符串 / 常量同口径去重（`[kills + 0, "kills"]` 报重复）。
        """
        ranked = top_points_multi(
            self.points, metrics, n, maximize=maximize, metric_value=metric_value
        )
        kept = tuple(point for point, _values in ranked)
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return WhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    def top_grid_by(
        self, group_by: Sequence[str], metric: Any, n: int, *, maximize: bool = False
    ) -> "WhatIfResult":
        """按轴分组、每组内按单个数值指标取前 N 名的子网格（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 无分组 Top-N」）。

        - `group_by`：非空轴名序列（可一个轴如 `["backpressure.some_threshold"]`，或多个轴；`ro.lmk.*` 写法经
          `canonical_axis_name` 归一）；规则同 `pivot_n`：传单个字符串 / bytes / 映射 / 非可迭代报
          `group_by 必须是轴名序列（如 [...]），不能只传一个字符串 '...'` / `group_by 必须是轴名序列，得到 ...`，空序列
          `group_by 不能为空`，每个轴名必须是非空字符串（否则 `group_by 里的每个轴名必须是非空字符串，得到 ...`），未知轴
          `未知轴 '...'（本网格的轴: ...）` / `无法识别的轴名 ...`，归一后重复 `group_by 需要 N 个不同的轴（'...' 重复）`；
        - `metric` / `maximize` / `n` 口径同 `top_grid`（单指标、默认越小越好、`maximize` 必须是 bool、`n >= 1` 的 int）；
          校验顺序：`metric` → `maximize` → `n` → `group_by` → `points` 不能为空；
        - 分组与顺序：分组键 = 点在 `group_by` 各轴上的取值元组；各组按 `group_by` 轴顺序对 `axis_values` 做笛卡尔展开
          （第 1 个轴最外层）依次输出、没有点的组跳过；组内用 `rank_points` 稳定排序取前 `min(n, 组内点数)` 名（并列保持
          原顺序）；返回 `[(point, float(指标值)), ...]` 展平后的扁平顺序；
        - 返回**新的** `WhatIfResult`：`points` 按上述顺序复用原不可变点对象、`axis_names` 保留、`axis_values` 按保留点
          收窄（仍按原顺序、不删轴）；原结果不被修改；子网格上既有查询照常可用。实现委托 `whatif_query.top_points_by_group`
          （见 knowledge/04 4.31 节）。
        7.65：`metric` 还可传排序键表达式节点；表达式里的聚合 / 分组 / 嵌套聚合在**每个组自己的点集**上求值（候选点集 = 该组内的点，
        组内只有 1 个点时分组聚合即该点自身取值），不是全网格口径。
        """
        ranked = top_points_by_group(
            self.points,
            metric,
            n,
            group_by,
            axis_names=self.axis_names,
            axis_values=self.axis_values,
            canonicalize=canonical_axis_name,
            maximize=maximize,
            metric_value=metric_value,
        )
        kept = tuple(point for point, _value in ranked)
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return WhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )


def run_grid(
    base: SimConfig,
    processes_factory: Callable[[], Iterable[SimProcess]],
    steps: Iterable[Tuple[int, int] | Tuple[int, int, Iterable[Tuple[int, int]]]],
    axes: Dict[str, Sequence[Any]],
    *,
    free_kb: Optional[int] = None,
    max_points: int = DEFAULT_MAX_POINTS,
) -> WhatIfResult:
    """对 `axes` 的笛卡尔积逐点回放 `MemorySimulator`，返回 `WhatIfResult`。

    - `processes_factory`：每个点调用一次，返回该次回放用的全新 `SimProcess` 列表（进程会被仿真改写，
      不能跨点复用同一个对象）；
    - `steps`：`(ts_ms, alloc_kb)` 二元组或 `(ts_ms, alloc_kb, accesses)` 三元组序列（与
      `MemorySimulator.run` 同序，7.18 节），先物化成 list 供每个点复用（三元组的 `accesses` 也物化成
      元组，空事件可写 `()` 或省略不写）；其它长度的步骤抛 `ValueError`；
    - `free_kb`：透传给 `MemorySimulator`（None = 按 `mem_total_kb - 进程驻留` 计算）；
    - `max_points`：点数上限（防止轴/取值过多把 CI 拖垮）。
    """
    if not axes:
        raise ValueError("axes 不能为空（至少给一个参数轴）")
    if max_points < 1:
        raise ValueError("max_points 必须 >= 1")
    canonical_axes: Dict[str, Tuple[str, str]] = {}
    axis_values: Dict[str, Tuple[Any, ...]] = {}
    for raw_name, raw_values in axes.items():
        canon = canonical_axis_name(raw_name)
        if canon in canonical_axes:
            raise ValueError(f"轴名归一后重复: {raw_name!r} 与已有轴都指向 {canon}")
        values = tuple(raw_values)
        if not values:
            raise ValueError(f"轴 {raw_name!r} 的取值不能为空")
        canonical_axes[canon] = normalize_axis(raw_name)
        axis_values[canon] = values
    kinds = {kind for kind, _field in canonical_axes.values()}
    if "lmkd" in kinds and base.lmkd is None:
        raise ValueError("lmkd.* / ro.lmk.* 轴需要 base 配置已设置 lmkd（LmkdConfig）")
    if "backpressure" in kinds and base.psi_backpressure is None:
        raise ValueError(
            "backpressure.* 轴需要 base 配置已设置 psi_backpressure（PsiBackpressureConfig）"
        )
    if "swap_cost" in kinds and base.swap_cost is None:
        raise ValueError("swap_cost.* 轴需要 base 配置已设置 swap_cost（SwapCostConfig）")
    if "swap_in" in kinds and base.swap_in is None:
        raise ValueError("swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）")
    if "swap_in_heat" in kinds and base.swap_in_heat is None:
        raise ValueError(
            "swap_in_heat.* 轴需要 base 配置已设置 swap_in_heat（SwapInHeatConfig）"
        )
    if "zram_compress" in kinds and base.zram_compress is None:
        raise ValueError(
            "zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）"
        )
    axis_names = tuple(canonical_axes)
    total = 1
    for vals in axis_values.values():
        total *= len(vals)
    if total > max_points:
        raise ValueError(f"参数网格共 {total} 个点，超过 max_points={max_points}")
    step_list: List[
        Tuple[int, int] | Tuple[int, int, Tuple[Tuple[int, int], ...]]
    ] = []
    for item in steps:
        step = tuple(item)
        if len(step) == 2:
            ts_ms, alloc_kb = step
            step_list.append((int(ts_ms), int(alloc_kb)))
        elif len(step) == 3:
            ts_ms, alloc_kb, accesses = step
            step_list.append(
                (
                    int(ts_ms),
                    int(alloc_kb),
                    tuple((int(pid), int(kb)) for pid, kb in accesses),
                )
            )
        else:
            raise ValueError(
                "steps 的每一步必须是 (ts_ms, alloc_kb) 或 (ts_ms, alloc_kb, accesses)"
            )
    points: List[WhatIfPoint] = []
    for combo in itertools.product(*(axis_values[n] for n in axis_names)):
        params = dict(zip(axis_names, combo))
        try:
            cfg = make_config(base, params)
            sim = MemorySimulator(cfg, processes_factory(), free_kb=free_kb)
            sim.run(step_list)
        except ValueError as exc:
            raise ValueError(f"参数组合 {format_params(params)} 非法: {exc}") from exc
        kill_steps = tuple(
            idx + 1 for idx, result in enumerate(sim.history) if result.kills
        )
        points.append(
            WhatIfPoint(params=params, summary=sim.summary(), kill_steps=kill_steps)
        )
    return WhatIfResult(axis_names=axis_names, axis_values=axis_values, points=tuple(points))
