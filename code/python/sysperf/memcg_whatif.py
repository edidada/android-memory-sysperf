"""cgroup v2 限额调参 what-if 扫描（`memory.high` / `memory.max` / 共享 zram 上限 / 压缩比 → 指标表 / 主效应 / 交互表 / 帕累托前沿）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.3 节。

`memcg.py` 只能一次回放一个给定限额（走查 M/N 手算）；真机调优时更常问的是「这组限额换一个取值会怎样」：
给后台组的 `memory.high` 设 1 000 还是 1 600？共享 zram 上限从 0 加到 1 000 能不能把那 3 步节流换成 1 步换出？
`memory.max` 卡在 1 300 会不会换来一次组内 OOM kill，还是留到 1 600 让它只节流不杀？本模块把这类问题做成
可单测的笛卡尔积扫描（内核仍是 `MemcgSimulator`，`run_memcg_grid` 逐点新建成员账本后回放同一 `steps`）：

- 轴（axis）是「参数名 → 取值序列」，支持两种写法：
  - `memcg.<MemcgConfig 字段>`：共享配置的标量数值字段 `zram_limit_kb / compress_ratio / kill_adj /
    compress_ms_per_mb / swap_cost_some_per_mb / swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb /
    swap_in_cost_some_per_mb`（`psi` 嵌套配置与 bool 字段 `kill_heaviest` 不是轴）；
  - `group.<组名>.<字段>`：某个组的限额字段 `high_kb`（`memory.high`）、`max_kb`（`memory.max`）、
    `oom_group`（`memory.oom.group`，bool 轴：`True` = 整组一起杀、`False` = 只杀触发者）、`low_kb`（`memory.low`
    软保护，默认 0）或 `compressibility`（组可压缩页比例 c ∈ (0, 1]，默认 1.0，7.26）；**后两者在纯
    `MemcgSimulator` 回放里不改变任何指标**——`low_kb` 只在 `memcg_global.MemcgGlobalLink` 的整机回收里生效（见
    knowledge/04 4.8），`compressibility` 只在 `GlobalLinkConfig.zram_compress` 已配置时的整机回收阶梯二生效
    （见 knowledge/04 4.11），这里能被扫只是 `GROUP_FIELDS` 由字段推导的自然结果；
    组名必须出现在 `base_groups` 里，否则 `ValueError`。
- `run_memcg_grid(base_groups, members_factory, steps, axes, *, config=None, free_kb=0, max_points=256)` 对每个组合：
  `apply_axes`（frozen `replace`，不改原对象）→ `members_factory()` 新建一份 `MemcgMember`（成员账本会被仿真改写，
  不能跨点复用）→ `MemcgSimulator(...).run(steps)` → 把 `summary()` 扁平化成指标字典（`flatten_memcg_summary`）并
  补一个派生指标 `free_floor_kb`（全程宿主空闲最低点 = `min(r.free_kb)`），同时记录出现组内 OOM kill 的步序号；
- `MemcgWhatIfPoint` 的指标命名：
  - 顶层：`steps / free_kb / zram_used_kb / zram_peak_kb / free_floor_kb`；
  - 每组：`group.<组名>.<字段>`（`usage_kb / peak_usage_kb / high_events / max_events / oom_events / oom_kills /
    oom_group_kills / throttled_steps / reclaimed_file_kb / swapped_kb / compress_ms / swap_cost_some /
    swap_in_kb / swap_in_ms / swap_in_cost_some / psi_some_avg10 /
    psi_full_avg10 / psi_peak_some_avg10 / psi_peak_full_avg10 / killed_pids`）；
  - 跨组汇总：`oom_kills_total / oom_group_kills_total / throttled_steps_total / reclaimed_file_kb_total / swapped_kb_total /
    compress_ms_total / swap_cost_some_total / swap_in_kb_total / swap_in_ms_total / swap_in_cost_some_total`；
  - 派生：`first_oom_kill_step`（首次组内 OOM kill 的 1-based 步号，没有则 None）/ `oom_kill_steps`（发生 kill 的步数）；
- `MemcgWhatIfResult` 提供 `find` / `values` / `best` / `marginal`（单轴均值 = 主效应）/ `pivot`（两轴交叉表 = 交互）/
  `pivot3`（三轴交叉表）/ `pivot_n`（通用 N 轴交叉表）/ `pareto`（多指标帕累托前沿，可把个别指标标 `maximize`）/
  `score`（多指标 min–max 归一化加权评分排名）/ `rows`（表格行）；这些查询方法的实现全部委托给公共模块
  `whatif_query.py`（与 `lmkd_whatif.WhatIfResult` 共用同一份实现，见 knowledge/12 7.15 节）。
  7.42 另有 `filter_grid(where)`：按 `values()` 口径的派生指标过滤子网格（复用只读过滤层 `memcg_global_filter`，
  返回新 `MemcgWhatIfResult`，`axis_values` 收窄、点复用；见 knowledge/04 4.27 节）；7.43 起 `where` 支持
  `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` 与 `MetricAll` / `MetricAny` / `MetricNot` 的布尔组合
  嵌套（见 knowledge/04 4.28 节）；7.44 起另有 `top_grid(metric, n, *, maximize=False)`：按单个数值指标稳定
  排序取前 N 名的子网格（`points` 按排名顺序复用、`axis_values` 收窄；委托 `whatif_query.top_points`，
  见 knowledge/04 4.29 节）。；7.46 另有 `top_grid_multi(metrics, n, *, maximize=())`（多指标字典序 Top-N）与 `top_grid_by(group_by, metric, n, *, maximize=False)`（按轴分组每组 Top-N），见 knowledge/04 4.31 节）。

约束（都会抛 `ValueError`，信息里带出错的轴或组合）：
- `axes` 不能为空；每个轴的取值不能为空；轴名归一后不能重复；总点数不能超过 `max_points`（默认 256）；
- 轴名无法识别、`MemcgConfig` / `MemcgGroupConfig` 字段名不认识、组名不在 `base_groups` 里；
- 某个组合本身非法（如 `group.bg.high_kb=-1`、`memcg.compress_ratio=1.0`、`memcg.kill_adj=1200`）时，异常信息以
  `参数组合 {...} 非法:` 开头，保留原始 `ValueError` 说明作为 `__cause__`。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, fields, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
    MemcgSimulator,
)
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

MEMCG_AXIS_PREFIX = "memcg."
GROUP_AXIS_PREFIX = "group."

# MemcgConfig 中可作为轴的标量数值字段（排除 bool 与嵌套的 psi 配置）
MEMCG_CONFIG_FIELDS = frozenset(
    f.name
    for f in fields(MemcgConfig)
    if not isinstance(f.default, bool) and isinstance(f.default, (int, float))
)
# MemcgGroupConfig 中可作为轴的字段（组名不是轴）
GROUP_FIELDS = frozenset(f.name for f in fields(MemcgGroupConfig) if f.name != "name")

# 派生指标（不在扁平化 summary 里）
DERIVED_METRICS = ("first_oom_kill_step", "oom_kill_steps")

DEFAULT_MAX_POINTS = 256


def parse_axis(name: str) -> Tuple[str, str, str]:
    """解析轴名，返回 `(kind, group, field)`。

    - `memcg.<字段>` → `("memcg", "", <MemcgConfig 标量数值字段>)`（`zram_limit_kb / compress_ratio / kill_adj /
      compress_ms_per_mb / swap_cost_some_per_mb / swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb /
      swap_in_cost_some_per_mb`）；
    - `group.<组名>.<字段>` → `("group", <组名>, <high_kb|max_kb|oom_group|low_kb|compressibility>)`；
    - 其他写法 → `ValueError`。
    """
    if not isinstance(name, str) or not name:
        raise ValueError(f"轴名必须是非空字符串，收到 {name!r}")
    if name.startswith(MEMCG_AXIS_PREFIX):
        field = name[len(MEMCG_AXIS_PREFIX):]
        if field not in MEMCG_CONFIG_FIELDS:
            raise ValueError(f"未知的 MemcgConfig 轴字段: {name}")
        return "memcg", "", field
    if name.startswith(GROUP_AXIS_PREFIX):
        rest = name[len(GROUP_AXIS_PREFIX):]
        group, sep, field = rest.rpartition(".")
        if not sep or not group or field not in GROUP_FIELDS:
            raise ValueError(
                f"未知的 MemcgGroupConfig 轴: {name}（写法 group.<组名>.high_kb、max_kb、oom_group、low_kb 或 compressibility）"
            )
        return "group", group, field
    raise ValueError(
        f"无法识别的轴名 {name!r}（支持 memcg.<MemcgConfig 字段>、group.<组名>.high_kb|max_kb|oom_group|low_kb|compressibility）"
    )


def canonical_axis_name(name: str) -> str:
    """轴名的规范写法：`memcg.<字段>` 或 `group.<组名>.<字段>`。"""
    kind, group, field = parse_axis(name)
    if kind == "memcg":
        return f"{MEMCG_AXIS_PREFIX}{field}"
    return f"{GROUP_AXIS_PREFIX}{group}.{field}"


def apply_axes(
    groups: Sequence[MemcgGroupConfig],
    config: MemcgConfig,
    params: Mapping[str, Any],
) -> Tuple[Tuple[MemcgGroupConfig, ...], MemcgConfig]:
    """按 `params`（轴名 → 值）替换组限额与全局配置，返回新的 `(groups, config)`，原对象不被修改。

    - `memcg.*` 轴写进 `MemcgConfig`（`dataclasses.replace`，构造校验立即触发：`zram_limit_kb < 0`、
      `compress_ratio <= 1`（含 NaN）、`kill_adj` 越界都会 `ValueError`）；
    - `group.<组名>.*` 轴只替换该组的 `MemcgGroupConfig`（`high_kb / max_kb / low_kb` 为负、`oom_group` 非 bool、
      `compressibility` 不在 (0, 1] → `ValueError`；`low_kb` / `compressibility` 在纯组内限额回放里不改变指标，
      见模块 docstring）；组名不在 `groups` 里 → `ValueError`。
    """
    base_names = [g.name for g in groups]
    memcg_updates: Dict[str, Any] = {}
    group_updates: Dict[str, Dict[str, Any]] = {}
    for name, value in params.items():
        kind, group, field = parse_axis(name)
        if kind == "memcg":
            memcg_updates[field] = value
        else:
            if group not in base_names:
                raise ValueError(f"未知的组: {group!r}（可用的组: {', '.join(base_names)}）")
            group_updates.setdefault(group, {})[field] = value
    cfg = config
    if memcg_updates:
        cfg = replace(cfg, **memcg_updates)
    out: List[MemcgGroupConfig] = []
    for g in groups:
        updates = group_updates.get(g.name)
        out.append(replace(g, **updates) if updates else g)
    return tuple(out), cfg


def flatten_memcg_summary(summary: Mapping[str, Any]) -> Dict[str, Any]:
    """把 `MemcgSimulator.summary()` 扁平化成 `指标名 → 值` 字典，供 what-if 查询 / 评分 / 帕累托使用。

    - 顶层：`steps / free_kb / zram_used_kb / zram_peak_kb`；
    - 每组：`group.<组名>.<summary 里该组的每个键>`（`killed_pids` 拷贝成新 list；含换出代价 `compress_ms` /
      `swap_cost_some` 与换入 `swap_in_kb / swap_in_ms / swap_in_cost_some`）；
    - 跨组汇总：`oom_kills_total / oom_group_kills_total / throttled_steps_total / reclaimed_file_kb_total / swapped_kb_total /
      compress_ms_total / swap_cost_some_total / swap_in_kb_total / swap_in_ms_total / swap_in_cost_some_total`
      （三个代价总额逐组累加后 `round(…, 3)`，`swap_in_kb_total` 为整数 kB）。
    """
    flat: Dict[str, Any] = {
        "steps": summary["steps"],
        "free_kb": summary["free_kb"],
        "zram_used_kb": summary["zram_used_kb"],
        "zram_peak_kb": summary["zram_peak_kb"],
    }
    oom_kills_total = 0
    oom_group_kills_total = 0
    throttled_total = 0
    reclaimed_total = 0
    swapped_total = 0
    compress_total = 0.0
    swap_cost_some_total = 0.0
    swap_in_kb_total = 0
    swap_in_ms_total = 0.0
    swap_in_cost_some_total = 0.0
    for name, g in summary["groups"].items():
        oom_kills_total += g["oom_kills"]
        oom_group_kills_total += g.get("oom_group_kills", 0)
        throttled_total += g["throttled_steps"]
        reclaimed_total += g["reclaimed_file_kb"]
        swapped_total += g["swapped_kb"]
        compress_total = round(compress_total + g.get("compress_ms", 0.0), 3)
        swap_cost_some_total = round(
            swap_cost_some_total + g.get("swap_cost_some", 0.0), 3
        )
        swap_in_kb_total += g.get("swap_in_kb", 0)
        swap_in_ms_total = round(swap_in_ms_total + g.get("swap_in_ms", 0.0), 3)
        swap_in_cost_some_total = round(
            swap_in_cost_some_total + g.get("swap_in_cost_some", 0.0), 3
        )
        for key, value in g.items():
            flat[f"group.{name}.{key}"] = list(value) if key == "killed_pids" else value
    flat["oom_kills_total"] = oom_kills_total
    flat["oom_group_kills_total"] = oom_group_kills_total
    flat["throttled_steps_total"] = throttled_total
    flat["reclaimed_file_kb_total"] = reclaimed_total
    flat["swapped_kb_total"] = swapped_total
    flat["compress_ms_total"] = compress_total
    flat["swap_cost_some_total"] = swap_cost_some_total
    flat["swap_in_kb_total"] = swap_in_kb_total
    flat["swap_in_ms_total"] = swap_in_ms_total
    flat["swap_in_cost_some_total"] = swap_in_cost_some_total
    return flat


@dataclass(frozen=True)
class MemcgWhatIfPoint:
    """网格里的一个限额参数组合及其回放结果。"""

    params: Dict[str, Any]  # 规范轴名 → 本点取值
    summary: Dict[str, Any]  # 扁平化指标（flatten_memcg_summary）+ free_floor_kb
    kill_steps: Tuple[int, ...] = ()  # 出现组内 OOM kill 的步序号（1-based）

    @property
    def first_oom_kill_step(self) -> Optional[int]:
        """首次出现组内 OOM kill 的步序号（1-based）；整段回放没有 kill 为 None。"""
        return self.kill_steps[0] if self.kill_steps else None


def metric_value(point: MemcgWhatIfPoint, name: str) -> Any:
    """取指标值：扁平化 summary 字段（含 `group.<组>.<字段>` / `*_total` / `free_floor_kb`），
    或派生指标 `first_oom_kill_step` / `oom_kill_steps`（出现 kill 的步数）。"""
    if name == "first_oom_kill_step":
        return point.first_oom_kill_step
    if name == "oom_kill_steps":
        return len(point.kill_steps)
    if name in point.summary:
        return point.summary[name]
    raise ValueError(
        f"未知指标 {name!r}（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )


@dataclass(frozen=True)
class MemcgWhatIfResult:
    """`run_memcg_grid` 的返回值：轴定义 + 每个组合的点 + 若干汇总查询（实现委托 `whatif_query.py` 公共层）。"""

    axis_names: Tuple[str, ...]
    axis_values: Dict[str, Tuple[Any, ...]]
    points: Tuple[MemcgWhatIfPoint, ...]

    def __len__(self) -> int:
        return len(self.points)

    def find(self, params: Mapping[str, Any]) -> MemcgWhatIfPoint:
        """按参数查唯一的点（可只给部分轴）。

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

    def best(self, metric: Any, *, minimize: bool = True) -> MemcgWhatIfPoint:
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
    ) -> List[MemcgWhatIfPoint]:
        """多指标帕累托前沿（默认所有指标越小越好，`maximize` 里的指标越大越好），保持网格顺序。

        - 定义：`a` 支配 `b` ⇔ 对每个指标 `a` 都不差于 `b`（minimize 时 `a <= b`，maximize 时 `a >= b`），
          且至少一个指标严格更优；
        - 不被任何其他点支配的点进入前沿；指标向量完全相同的点只保留网格里最先出现的那个；
        - `metrics` 为空、`maximize` 含不在 `metrics` 里的指标、指标未知或为 None → `ValueError`。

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
    ) -> List[Tuple[MemcgWhatIfPoint, float]]:
        """多指标加权评分：每个指标先在网格内做 min–max 归一化到 `[0, 1]`，再按 `weights` 加权求和。

        - 默认所有指标「越小越好」：`norm = (x − min) / (max − min)`；列在 `maximize` 里的指标
          「越大越好」：`norm = (max − x) / (max − min)`；某指标在所有点上取值相同（`max == min`）→ `norm = 0.0`；
        - 得分越小越好：`score = round(Σ weight × norm, 6)`；返回 `[(point, score), ...]`，按 score 升序
          （稳定排序，并列保持网格顺序）；
        - 校验：`weights` 为空、权重非数值 / 为负、`maximize` 含不在 `weights` 里的指标、指标未知或指标在
          某点为 `None`（如无 kill 时的 `first_oom_kill_step`）→ `ValueError`。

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

    def filter_grid(self, where: Any = None) -> "MemcgWhatIfResult":
        """按派生指标过滤出子网格（7.42；7.43 支持 all / any / not 布尔组合与嵌套）。

        - `where`：派生指标条件，写法与 `memcg_global_filter` 相同（`MetricWhere(metric, op, value)`，本模块亦导出
          同一 `MetricWhere` 与 `MetricAll / MetricAny / MetricNot`；三元组 `(metric, op, value)` / 映射
          `{"metric", "op", "value"}` / 布尔映射 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` / 它们的任意
          可迭代序列，序列是隐式 AND、保序短路）；运算符 ∈ `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`；
          入口校验用 `check_filter_expr`（嵌套层数上限 `FILTER_MAX_DEPTH = 32`）；
        - 指标名与 `values()` 同口径（`metric_value`：扁平化 summary 字段 `group.<组>.<字段>` / `*_total` /
          `free_floor_kb` 等，或派生指标 `first_oom_kill_step` / `oom_kill_steps`）；未知指标报
          `未知指标 '...'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）`；
        - `where` 为空（`None` / 空序列 / 空迭代器）→ `ValueError("filter_grid 至少需要一个指标条件（where）")`；
        - 返回**新的** `MemcgWhatIfResult`：`axis_names` 原样保留；`axis_values` 按保留点收窄为该轴实际出现过的
          取值（仍按原 `axis_values` 顺序，不删轴）；`points` 保持原网格顺序并复用不可变点对象；原结果不被修改；
        - 过滤后没有任何点 → `ValueError`：`按指标条件 oom_kills_total >= 1 过滤后没有任何点（当前网格共 6 个点）`
          （布尔组合用 `memcg_global_filter.describe_filter` 格式化，如 `... 或 ...`、`非(...)`）；
          `None` / `bool` / 不可比较类型的报错文案见 `memcg_global_filter.metric_matches`；
        - 子网格上 `find / values / best / marginal / pivot / pivot_n / pareto / score / rows` 照常可用。
        """
        expr = check_filter_expr(where)
        kept = filter_by_metrics(self.points, expr, metric_getter=metric_value)
        if not kept:
            raise ValueError(
                f"按指标条件 {describe_filter(expr)} 过滤后没有任何点（当前网格共 {len(self.points)} 个点）"
            )
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return MemcgWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    def top_grid(self, metric: Any, n: int, *, maximize: bool = False) -> "MemcgWhatIfResult":
        """按单个数值指标排序取前 N 名的子网格（7.44，闭合 7.43 报告 §6 遗留「`filter_grid` 无排序 Top-N」）。

        - `metric`：指标名，口径同 `values()` / `best(metric)`（`metric_value`：扁平化 summary 字段
          `group.<组>.<字段>` / `*_total` / `free_floor_kb` 等，或派生指标 `first_oom_kill_step` / `oom_kill_steps`）；
          未知指标报 `未知指标 '...'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）`；
        - `n`：取前几名，必须是 `>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于点数时
          返回全部点的全排序（不报错）；
        - `maximize`：默认 `False` 越小越好（与 `best(minimize=True)` / `pareto` / `score` 同一默认方向），
          `True` 越大越好；非 bool 报 `maximize 必须是 bool，得到 ...`；`metric` 非空字符串校验同口径
          （`metric 必须是非空字符串，得到 ...`）；
        - 取值口径：某点为 `None`（如无组内 OOM kill 时的 `first_oom_kill_step`）报
          `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与 `best` 逐字一致）；非数值报
          `指标 '...' 不是数值: ...`；`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`；
        - 稳定排序：取值并列时保持原网格顺序；返回**新的** `MemcgWhatIfResult`：`points` 按**排名顺序**（最优在前）
          复用原不可变点对象、`axis_names` 原样保留、`axis_values` 按保留点收窄（仍按原顺序、不删轴）；原结果不被修改；
        - 常与 `filter_grid` 连用（先布尔过滤再排序取头部）；子网格上 `find / values / best / marginal / pivot /
          pivot_n / pareto / score / rows / filter_grid / top_grid` 照常可用。实现委托 `whatif_query.top_points`。

        7.65：`metric` 还可传排序键表达式节点（`memcg_global_filter` 的十类节点：`MetricBinary` / `MetricCall` / `MetricNeg` 与七类聚合节点
        `MetricAggregate` / `MetricQuantile` / `MetricWeighted` / `MetricGroupAggregate` / `MetricGroupQuantile` /
        `MetricGroupWeightedQuantile` / `MetricGroupWeighted`，可任意嵌套，如 `avg_by("group.bg.high_kb", "free_kb") - "free_kb"`）；
        表达式键在**整个候选点集** `self.points` 上求值（聚合 / 分组 / 嵌套聚合基准是全部点，分组轴读 `point.params[轴名]`），
        折成指标名的节点（`free_kb + 0`）与直接传指标名同序、折成常量的节点（`free_kb - free_kb` → `0.0`）每点同值稳定保序；
        表达式键报错主语是归一后的指标名或表达式描述（`avg_by(g, kills)`、`(kills - avg_by(g, kills))`、`0.0`），旧指标名文案逐字不变。
        """
        ranked = top_points(
            self.points, metric, n, maximize=maximize, metric_value=metric_value
        )
        kept = tuple(point for point, _value in ranked)
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return MemcgWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )


    # ---------- 7.46：多指标字典序 Top-N 与按轴分组每组 Top-N（top_grid 的排序侧增强） ----------
    def top_grid_multi(
        self, metrics: Any, n: int, *, maximize: Any = ()
    ) -> "MemcgWhatIfResult":
        """按多个数值指标做字典序排序取前 N 名的子网格（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 单指标无多指标字典序」）。

        - `metrics`：非空指标名序列（字典序：先比第 1 个，相等再比下一个），每个指标口径同 `top_grid(metric, ...)`
          （`metric_value`：扁平化 summary 字段 `group.<组>.<字段>` / `*_total` / `free_floor_kb` 等，或派生指标
          `first_oom_kill_step` / `oom_kill_steps`；未知指标报 `未知指标 '...'（可用扁平化 summary 字段、first_oom_kill_step、
          oom_kill_steps）`）；传单个字符串报 `metrics 必须是指标名序列（如 [...]），不能只传一个字符串 '...'`；空序列报
          `metrics 不能为空`；某项不是非空字符串报 `metrics 里的每个指标名必须是非空字符串，得到 ...`；重复指标报
          `metrics 不能有重复指标 '...'`；
        - `maximize`：指标名序列或单个指标名（默认 `()` = 全部越小越好；与 `pareto` / `score` 同一约定），列在其中的
          指标越大越好；非序列 / 含 bool 等报 `maximize 必须是指标名序列或单个指标名，得到 ...`，某项不是非空字符串
          报 `maximize 里的每个指标名必须是非空字符串，得到 ...`，含不在 `metrics` 里的指标报
          `maximize 含有不在 metrics 中的指标: '...'`；
        - `n`：`>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于点数时返回全部点的全排序；
        - 校验顺序：`metrics` → `maximize` → `n` → `points` 不能为空；取值 `None` / `NaN` / 非数值 / 未知指标报错口径同 `top_grid`；
        - 并列稳定：整个指标向量完全并列时保持原网格顺序；返回**新的** `MemcgWhatIfResult`：`points` 按**排名顺序**复用
          原不可变点对象、`axis_names` 保留、`axis_values` 按保留点收窄（仍按原顺序、不删轴）；原结果不被修改；单指标且
          `maximize=()` 时与 `top_grid(metric, n, maximize=False)` 同序。实现委托 `whatif_query.top_points_multi`
          （见 knowledge/04 4.31 节）。

        7.65：`metrics` 每项还可为排序键表达式节点（与 `top_grid` 同一口径，整列在整个 `self.points` 上求值），`maximize` 每项同理
        且可直接传单个节点（如 `maximize=[avg_by("group.bg.high_kb", "free_kb")]`）；节点先归一，折成指标名 / 常量的节点与
        同值字符串 / 常量同口径去重（`[free_kb + 0, "free_kb"]` 报重复）。
        """
        ranked = top_points_multi(
            self.points, metrics, n, maximize=maximize, metric_value=metric_value
        )
        kept = tuple(point for point, _values in ranked)
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return MemcgWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    def top_grid_by(
        self, group_by: Sequence[str], metric: Any, n: int, *, maximize: bool = False
    ) -> "MemcgWhatIfResult":
        """按轴分组、每组内按单个数值指标取前 N 名的子网格（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 无分组 Top-N」）。

        - `group_by`：非空轴名序列（可一个轴如 `["group.bg.high_kb"]`，或多个轴；轴写法同 `parse_axis`，经
          `canonical_axis_name` 归一）；规则同 `pivot_n`：传单个字符串 / bytes / 映射 / 非可迭代报
          `group_by 必须是轴名序列（如 [...]），不能只传一个字符串 '...'` / `group_by 必须是轴名序列，得到 ...`，空序列
          `group_by 不能为空`，每个轴名必须是非空字符串（否则 `group_by 里的每个轴名必须是非空字符串，得到 ...`），未知轴
          `未知轴 '...'（本网格的轴: ...）` / `无法识别的轴名 ...`，归一后重复 `group_by 需要 N 个不同的轴（'...' 重复）`；
        - `metric` / `maximize` / `n` 口径同 `top_grid`（单指标、默认越小越好、`maximize` 必须是 bool、`n >= 1` 的 int）；
          校验顺序：`metric` → `maximize` → `n` → `group_by` → `points` 不能为空；
        - 分组与顺序：分组键 = 点在 `group_by` 各轴上的取值元组；各组按 `group_by` 轴顺序对 `axis_values` 做笛卡尔展开
          （第 1 个轴最外层）依次输出、没有点的组跳过；组内用 `rank_points` 稳定排序取前 `min(n, 组内点数)` 名（并列保持
          原顺序）；返回 `[(point, float(指标值)), ...]` 展平后的扁平顺序；
        - 返回**新的** `MemcgWhatIfResult`：`points` 按上述顺序复用原不可变点对象、`axis_names` 保留、`axis_values` 按保留点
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
        return MemcgWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )


def run_memcg_grid(
    base_groups: Sequence[MemcgGroupConfig],
    members_factory: Callable[[], Iterable[MemcgMember]],
    steps: Iterable[Tuple[int, Sequence[MemcgCharge]]],
    axes: Mapping[str, Sequence[Any]],
    *,
    config: Optional[MemcgConfig] = None,
    free_kb: int = 0,
    max_points: int = DEFAULT_MAX_POINTS,
) -> MemcgWhatIfResult:
    """对 `axes` 的笛卡尔积逐点回放 `MemcgSimulator`，返回 `MemcgWhatIfResult`。

    - `base_groups`：基准组限额（每个点由 `apply_axes` 在其上替换，不被修改）；
    - `members_factory`：每个点调用一次，返回该次回放用的全新 `MemcgMember` 列表（成员账本会被仿真改写，
      不能跨点复用同一个对象）；
    - `steps`：`(ts_ms, charges)` 序列（与 `MemcgSimulator.run` 同序），先物化成 list 供每个点复用
      （`MemcgCharge` 是 frozen 的，可安全共享）；
    - `config`：基准 `MemcgConfig`（None = 默认配置）；`free_kb`：初始宿主空闲（透传）；
    - `max_points`：点数上限（防止轴 / 取值过多把 CI 拖垮）。
    """
    if not axes:
        raise ValueError("axes 不能为空（至少给一个参数轴）")
    if max_points < 1:
        raise ValueError("max_points 必须 >= 1")
    base_config = config if config is not None else MemcgConfig()
    base_names = [g.name for g in base_groups]
    canonical_axes: Dict[str, Tuple[str, str, str]] = {}
    axis_values: Dict[str, Tuple[Any, ...]] = {}
    for raw_name, raw_values in axes.items():
        canon = canonical_axis_name(raw_name)
        if canon in canonical_axes:
            raise ValueError(f"轴名归一后重复: {raw_name!r} 与已有轴都指向 {canon}")
        parsed = parse_axis(raw_name)
        if parsed[0] == "group" and parsed[1] not in base_names:
            raise ValueError(
                f"未知的组: {parsed[1]!r}（可用的组: {', '.join(base_names)}）"
            )
        values = tuple(raw_values)
        if not values:
            raise ValueError(f"轴 {raw_name!r} 的取值不能为空")
        canonical_axes[canon] = parsed
        axis_values[canon] = values
    axis_names = tuple(canonical_axes)
    total = 1
    for vals in axis_values.values():
        total *= len(vals)
    if total > max_points:
        raise ValueError(f"参数网格共 {total} 个点，超过 max_points={max_points}")
    step_list = [(int(ts_ms), list(charges)) for ts_ms, charges in steps]
    points: List[MemcgWhatIfPoint] = []
    for combo in itertools.product(*(axis_values[n] for n in axis_names)):
        params = dict(zip(axis_names, combo))
        try:
            groups, cfg = apply_axes(base_groups, base_config, params)
            sim = MemcgSimulator(groups, members_factory(), config=cfg, free_kb=free_kb)
            sim.run(step_list)
        except ValueError as exc:
            raise ValueError(f"参数组合 {format_params(params)} 非法: {exc}") from exc
        flat = flatten_memcg_summary(sim.summary())
        flat["free_floor_kb"] = min(
            (r.free_kb for r in sim.history), default=sim.free_kb
        )
        kill_steps = tuple(
            idx + 1
            for idx, result in enumerate(sim.history)
            if any(g.oom_killed is not None for g in result.groups)
        )
        points.append(
            MemcgWhatIfPoint(params=params, summary=flat, kill_steps=kill_steps)
        )
    return MemcgWhatIfResult(
        axis_names=axis_names, axis_values=axis_values, points=tuple(points)
    )
