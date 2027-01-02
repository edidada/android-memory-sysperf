"""cgroup v2 限额的代价-收益预设扫描：`memory.high` × 共享 zram 上限（可选压缩代价 / 压缩比 / 换入代价）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.4 / 4.7 节；`knowledge/12-end-to-end-reclaim-simulation.md` 第 8 节。

`memcg_whatif.py` 回答的是「换一个限额取值会怎样」，但真机调 `memory.high` 时只看 `free_kb` 会漏掉代价：
把后台组钉在 `high=1 000` 虽然宿主 `free` 更高、组峰值更低，代价是更多的节流步数（`throttled_steps`，分配被放慢）
和更多的 zram 换出（`swapped_kb` → 压缩 CPU 耗时 `compress_ms`、换出叠加的 some `swap_cost_some`）。
本轮再把 4.6 的组内换入（swap-in）代价也记进同一本账：换入 `swap_in_kb` 带来的解压 CPU 耗时 `swap_in_ms`、
叠加到该组 some 的 `swap_in_cost_some`，以及「换入 → 又超 high → 又换出」的抖动（`high_events` / PSI 峰值抬升）。
本模块在 `run_memcg_grid` 之上做一层「代价-收益预设」：

- 固定 2 个轴：`group.<组名>.high_kb`（限额，越低调得越紧）× `memcg.zram_limit_kb`（全机共享 zram 上限）；
- 可选追加 2 个换出代价 / 配置轴：`memcg.compress_ms_per_mb`（压缩代价系数，把换出量折成 CPU 毫秒）、
  `memcg.compress_ratio`（压缩比，换出同样的原始页占更少 zram、省更多宿主 `free`）；
- 可选追加 3 个换入轴（4.7）：`memcg.swap_in_kb_per_group_per_step`（每组每步换入预算）、
  `memcg.swap_in_decompress_ms_per_mb`（解压耗时系数）、`memcg.swap_in_cost_some_per_mb`（换入 some 代价系数）；
- 每个网格点展开成一行 `MemcgCostBenefitRow`：收益侧 `group_peak_usage_kb`（组入口峰值，越低越好）/
  `free_floor_kb`（全程宿主空闲最低点，越高越好）/ `reclaimed_file_kb` / `swapped_kb` / `total_reclaimed_kb`；
  代价侧 `throttled_steps`（节流步数）/ `high_events` / `compress_ms`（换出压缩耗时 ms）/
  `swap_cost_some`（换出叠加到该组 some avg10 的增量）/ `oom_kills`（跨组 OOM kill 总数）/
  `swap_in_kb`（换入原始匿名页 kB）/ `swap_in_ms`（换入解压耗时 ms）/ `swap_in_cost_some`（换入叠加 some）/
  `total_swap_ms`（= `compress_ms + swap_in_ms`，换出 + 换入 CPU 耗时合计）；
  体验侧 `psi_peak_some_avg10`（该组 PSI some 峰值）/ `zram_peak_kb`；另存本点的 `compress_ms_per_mb` /
  `compress_ratio` 与 3 个 `swap_in_*` 轴快照（没扫该轴时取 `base` 配置值）；
- `MemcgCostBenefitReport` 提供 `find(high_kb, zram_limit_kb, *, compress_ms_per_mb=None, compress_ratio=None,
  swap_in_kb_per_group_per_step=None, swap_in_decompress_ms_per_mb=None, swap_in_cost_some_per_mb=None)`、
  `pareto(metrics=PARETO_METRICS, maximize=())`、`score(weights, maximize=())` 与 `grid`（底层的
  `MemcgWhatIfResult`，可继续做 `marginal / pivot / pivot_n`）；`pareto` / `score` 直接委托公共查询层
  `whatif_query.py`（与 `lmkd_whatif` / `memcg_whatif` 同一份实现，报错文案与边界一致，见 knowledge/12 7.15）。
- 7.42 新增 `MemcgCostBenefitReport.filter_grid(where)`：按行摘要（`_row_summary` 20 键，与 `pareto / score`
  同口径）AND 过滤出子报告——`rows` 与 `grid.points` 按 1:1 逐 id 复用，`grid.axis_values` 与 `REPORT_FIELD_AXES`
  对应的轴元组属性（含带组名的 `high_kb`）收窄，空 `where` / 空结果 / 未知指标各有 `ValueError`
  （见 knowledge/04 4.27 节）；7.43 起 `where` 支持 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` 与
  `MetricAll` / `MetricAny` / `MetricNot` 的布尔组合嵌套（见 knowledge/04 4.28 节）；7.44 起另有
  `top_grid(metric, n, *, maximize=False)`：按行摘要 20 键之一稳定排序取前 N 名的子报告（`rows` / `grid.points`
  按排名顺序 1:1 复用、`REPORT_FIELD_AXES` 轴元组属性与带组名 `high_kb` 收窄；委托 `whatif_query.top_points`，
  见 knowledge/04 4.29 节）。；7.46 另有 `top_grid_multi(metrics, n, *, maximize=())`（多指标字典序 Top-N）与 `top_grid_by(group_by, metric, n, *, maximize=False)`（按轴分组每组 Top-N），见 knowledge/04 4.31 节）。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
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
    point_axis,
)
from .memcg_whatif import MemcgWhatIfPoint, MemcgWhatIfResult, canonical_axis_name, run_memcg_grid
from .whatif_query import (
    pareto as pareto_query,
    score as score_query,
    top_points,
    top_points_by_group,
    top_points_multi,
)

DEFAULT_HIGH_KB: Tuple[int, ...] = (0, 1_000, 1_600)
DEFAULT_ZRAM_LIMIT_KB: Tuple[int, ...] = (0, 1_000)
DEFAULT_MAX_POINTS = 256

HIGH_KB_AXIS_TEMPLATE = "group.{group}.high_kb"
ZRAM_LIMIT_AXIS = "memcg.zram_limit_kb"
COMPRESS_MS_AXIS = "memcg.compress_ms_per_mb"
COMPRESS_RATIO_AXIS = "memcg.compress_ratio"
SWAP_IN_BUDGET_AXIS = "memcg.swap_in_kb_per_group_per_step"
SWAP_IN_DECOMPRESS_AXIS = "memcg.swap_in_decompress_ms_per_mb"
SWAP_IN_COST_SOME_AXIS = "memcg.swap_in_cost_some_per_mb"

# 默认帕累托指标：组峰值（收益）+ 节流步数（CPU 节流代价）+ 压缩耗时（换出 CPU 代价），全部越小越好
PARETO_METRICS: Tuple[str, ...] = (
    "group_peak_usage_kb",
    "throttled_steps",
    "compress_ms",
)

# report.find 里按固定顺序补全的「可选轴」（含 4.7 的 3 条换入轴）
OPTIONAL_AXES: Tuple[str, ...] = (
    "compress_ms_per_mb",
    "compress_ratio",
    "swap_in_kb_per_group_per_step",
    "swap_in_decompress_ms_per_mb",
    "swap_in_cost_some_per_mb",
)

# 7.42：报告的轴元组字段名 → 网格规范轴名（`high_kb` 的规范轴名带组名，由 `filter_grid` 用 HIGH_KB_AXIS_TEMPLATE 拼）
REPORT_FIELD_AXES: Dict[str, str] = {
    "zram_limit_kb": ZRAM_LIMIT_AXIS,
    "compress_ms_per_mb": COMPRESS_MS_AXIS,
    "compress_ratio": COMPRESS_RATIO_AXIS,
    "swap_in_kb_per_group_per_step": SWAP_IN_BUDGET_AXIS,
    "swap_in_decompress_ms_per_mb": SWAP_IN_DECOMPRESS_AXIS,
    "swap_in_cost_some_per_mb": SWAP_IN_COST_SOME_AXIS,
}


@dataclass(frozen=True)
class MemcgCostBenefitRow:
    """`run_memcg_cost_benefit_scan` 网格里一个点的代价-收益展开。"""

    high_kb: int  # 被扫组的 memory.high（0 = 不设）
    zram_limit_kb: int  # 全机共享 zram 上限
    group_peak_usage_kb: int  # 收益：被扫组入口峰值 usage（越低越好）
    free_floor_kb: int  # 收益：全程宿主空闲最低点（越高越好）
    throttled_steps: int  # 代价：被扫组被 memory.high 节流的步数
    high_events: int  # 被扫组 memory.events high 次数
    reclaimed_file_kb: int  # 收益：被扫组回收的文件页 kB
    swapped_kb: int  # 收益：被扫组换出的原始匿名页 kB（同时是压缩代价的来源）
    compress_ms: float  # 代价：被扫组换出的 zram 压缩 CPU 耗时（ms）
    swap_cost_some: float  # 代价：被扫组换出叠加到 some avg10 的增量（百分点）
    psi_peak_some_avg10: float  # 体验：被扫组 memory.pressure some avg10 峰值
    oom_kills: int  # 代价：跨组 OOM kill 总数
    zram_peak_kb: int  # 体验：全机 zram 峰值占用
    compress_ms_per_mb: float = 0.0  # 本点压缩代价系数（未扫该轴时取 base 配置）
    compress_ratio: float = 2.0  # 本点压缩比（未扫该轴时取 base 配置）
    swap_in_kb: int = 0  # 代价：被扫组累计换入原始匿名页 kB（4.7）
    swap_in_ms: float = 0.0  # 代价：被扫组换入解压 CPU 耗时（ms）
    swap_in_cost_some: float = 0.0  # 代价：被扫组换入叠加到 some avg10 的增量（百分点）
    swap_in_kb_per_group_per_step: int = 0  # 本点每组每步换入预算（未扫该轴时取 base 配置）
    swap_in_decompress_ms_per_mb: float = 0.0  # 本点换入解压耗时系数（未扫该轴时取 base 配置）
    swap_in_cost_some_per_mb: float = 0.0  # 本点换入 some 代价系数（未扫该轴时取 base 配置）

    @property
    def total_reclaimed_kb(self) -> int:
        """被扫组总共回收的内存 kB（文件页 + 换出原始匿名页）。"""
        return self.reclaimed_file_kb + self.swapped_kb

    @property
    def total_swap_ms(self) -> float:
        """换出压缩 + 换入解压的 CPU 耗时合计（ms，`round(compress_ms + swap_in_ms, 3)`）。"""
        return round(self.compress_ms + self.swap_in_ms, 3)


def _row_summary(row: MemcgCostBenefitRow) -> Dict[str, Any]:
    """把一行展开成 `指标名 → 数值`（供 `whatif_query.pareto / score` 读取）。"""
    return {
        "high_kb": row.high_kb,
        "zram_limit_kb": row.zram_limit_kb,
        "compress_ms_per_mb": row.compress_ms_per_mb,
        "compress_ratio": row.compress_ratio,
        "group_peak_usage_kb": row.group_peak_usage_kb,
        "free_floor_kb": row.free_floor_kb,
        "throttled_steps": row.throttled_steps,
        "high_events": row.high_events,
        "reclaimed_file_kb": row.reclaimed_file_kb,
        "swapped_kb": row.swapped_kb,
        "total_reclaimed_kb": row.total_reclaimed_kb,
        "compress_ms": row.compress_ms,
        "swap_cost_some": row.swap_cost_some,
        "psi_peak_some_avg10": row.psi_peak_some_avg10,
        "oom_kills": row.oom_kills,
        "zram_peak_kb": row.zram_peak_kb,
        "swap_in_kb": row.swap_in_kb,
        "swap_in_ms": row.swap_in_ms,
        "swap_in_cost_some": row.swap_in_cost_some,
        "total_swap_ms": row.total_swap_ms,
    }


@dataclass(frozen=True)
class _RowView:
    """`whatif_query` 需要的点视图：`.params` + `.summary` + 原始 row。"""

    params: Dict[str, Any]
    summary: Dict[str, Any]
    row: MemcgCostBenefitRow


def _view_metric(view: _RowView, name: str) -> Any:
    if name in view.summary:
        return view.summary[name]
    raise ValueError(f"未知的 MemcgCostBenefitRow 指标 {name!r}")


def _row_view(row: MemcgCostBenefitRow) -> _RowView:
    params = {
        "high_kb": row.high_kb,
        "zram_limit_kb": row.zram_limit_kb,
        "compress_ms_per_mb": row.compress_ms_per_mb,
        "compress_ratio": row.compress_ratio,
        "swap_in_kb_per_group_per_step": row.swap_in_kb_per_group_per_step,
        "swap_in_decompress_ms_per_mb": row.swap_in_decompress_ms_per_mb,
        "swap_in_cost_some_per_mb": row.swap_in_cost_some_per_mb,
    }
    return _RowView(params=params, summary=_row_summary(row), row=row)


@dataclass(frozen=True)
class MemcgCostBenefitReport:
    """`run_memcg_cost_benefit_scan` 的返回值：扫描轴 + 行 + 底层 `MemcgWhatIfResult`。"""

    group: str
    grid: MemcgWhatIfResult
    high_kb: Tuple[int, ...]
    zram_limit_kb: Tuple[int, ...]
    rows: Tuple[MemcgCostBenefitRow, ...]
    compress_ms_per_mb: Tuple[float, ...] = ()
    compress_ratio: Tuple[float, ...] = ()
    swap_in_kb_per_group_per_step: Tuple[int, ...] = ()
    swap_in_decompress_ms_per_mb: Tuple[float, ...] = ()
    swap_in_cost_some_per_mb: Tuple[float, ...] = ()

    def __len__(self) -> int:
        return len(self.rows)

    @property
    def axis_names(self) -> Tuple[str, ...]:
        """本次扫描的规范轴名（与 `grid.axis_names` 一致）。"""
        return self.grid.axis_names

    def find(
        self,
        high_kb: int,
        zram_limit_kb: int,
        *,
        compress_ms_per_mb: Optional[float] = None,
        compress_ratio: Optional[float] = None,
        swap_in_kb_per_group_per_step: Optional[int] = None,
        swap_in_decompress_ms_per_mb: Optional[float] = None,
        swap_in_cost_some_per_mb: Optional[float] = None,
    ) -> MemcgCostBenefitRow:
        """按轴取值查唯一的行；未给的可选轴不参与匹配。

        - 给了不存在的取值 → `KeyError`；
        - 没给齐可选轴且匹配到多行 → `ValueError`（提示补全 `OPTIONAL_AXES` 里的其余轴，
          含 `compress_ms_per_mb` / `compress_ratio` 与 3 个 `swap_in_*` 轴）。
        """
        wanted: Dict[str, Any] = {"high_kb": high_kb, "zram_limit_kb": zram_limit_kb}
        if compress_ms_per_mb is not None:
            wanted["compress_ms_per_mb"] = compress_ms_per_mb
        if compress_ratio is not None:
            wanted["compress_ratio"] = compress_ratio
        if swap_in_kb_per_group_per_step is not None:
            wanted["swap_in_kb_per_group_per_step"] = swap_in_kb_per_group_per_step
        if swap_in_decompress_ms_per_mb is not None:
            wanted["swap_in_decompress_ms_per_mb"] = swap_in_decompress_ms_per_mb
        if swap_in_cost_some_per_mb is not None:
            wanted["swap_in_cost_some_per_mb"] = swap_in_cost_some_per_mb
        matched = [
            row
            for row in self.rows
            if all(getattr(row, key) == value for key, value in wanted.items())
        ]
        if not matched:
            given = ", ".join(f"{k}={v!r}" for k, v in wanted.items())
            raise KeyError(f"没有 {given} 对应的行")
        if len(matched) > 1:
            rest = [
                name
                for name in OPTIONAL_AXES
                if name not in wanted
                and len({getattr(row, name) for row in matched}) > 1
            ]
            raise ValueError(
                f"参数 {wanted} 匹配到 {len(matched)} 行，请补全其余轴: {', '.join(rest)}"
            )
        return matched[0]

    def pareto(
        self,
        metrics: Any = PARETO_METRICS,
        *,
        maximize: Any = (),
    ) -> List[MemcgCostBenefitRow]:
        """多指标帕累托前沿（默认越小越好，`maximize` 里的指标越大越好），保持行顺序。

        直接委托 `whatif_query.pareto`：`a` 支配 `b` ⇔ 全部指标不差于 `b` 且至少一项严格更优，
        向量完全相同的行只留先出现的；`metrics` 为空 / `maximize` 越界 / 指标未知 → `ValueError`。

        7.66：`metrics` 每项与 `maximize` 每项还可为排序键表达式节点（十类，行字段名即指标名，如 `avg_by(轴, 指标)`、
        `指标 - avg_by(轴, 指标)`）：按 `(行, grid 点)` 对委托 `whatif_query.pareto`——指标名取行指标（旧路径），表达式节点经
        `sort_key_values` 在整个网格点上求逐点数值列（`axis_getter = point_axis(grid 点, 轴)`）；`maximize` 可直接传单个节点；
        返回前沿里的原 `row` 对象，保持行顺序。
        """
        views = [_row_view(row) for row in self.rows]
        pairs = list(zip(views, self.grid.points))
        front = pareto_query(
            pairs,
            metrics,
            maximize=maximize,
            metric_value=lambda pair, name: _view_metric(pair[0], name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return [view.row for view, _point in front]

    def score(
        self,
        weights: Mapping[Any, float],
        *,
        maximize: Any = (),
    ) -> List[Tuple[MemcgCostBenefitRow, float]]:
        """多指标 min–max 归一化加权评分（越小越好），返回 `[(row, score)]` 按分数升序稳定排序。

        直接委托 `whatif_query.score`：`score = round(Σ weight × norm, 6)`，`max == min` → `norm = 0.0`；
        `weights` 为空 / 非数值 / 为负、`maximize` 越界、指标未知 → `ValueError`。

        7.66：`weights` 的键与 `maximize` 每项还可为排序键表达式节点（如 `avg_by(轴, 指标)`；节点可哈希直接作键）：按
        `(行, grid 点)` 对委托 `whatif_query.score`——权重校验 / 归一化 / 打分按归一后的键进行（重复键报 `weights 含有重复指标 ...`），
        表达式节点经 `sort_key_values` 在整个网格点上求逐点数值列（`axis_getter = point_axis(grid 点, 轴)`）；返回 `[(row, score)]`。
        """
        views = [_row_view(row) for row in self.rows]
        pairs = list(zip(views, self.grid.points))
        ranked = score_query(
            pairs,
            weights,
            maximize=maximize,
            metric_value=lambda pair, name: _view_metric(pair[0], name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return [(view.row, value) for (view, _point), value in ranked]

    def filter_grid(self, where: Any = None) -> "MemcgCostBenefitReport":
        """按行级派生指标过滤出子报告（7.42；7.43 支持 all / any / not 布尔组合与嵌套）。

        - `where`：指标条件，写法与 `memcg_global_filter` 相同（`MetricWhere(metric, op, value)`，本模块亦导出
          同一 `MetricWhere` 与 `MetricAll / MetricAny / MetricNot`；三元组 `(metric, op, value)` / 映射
          `{"metric", "op", "value"}` / 布尔映射 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` / 它们的任意
          可迭代序列，序列是隐式 AND、保序短路）；运算符 ∈ `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`；
          入口校验用 `check_filter_expr`（嵌套层数上限 `FILTER_MAX_DEPTH = 32`）；
        - 指标名 = `_row_summary(row)` 的 20 个键（与 `pareto / score` 的 `_view_metric` 同口径：`high_kb` /
          `zram_limit_kb` / `compress_ms_per_mb` / `compress_ratio` / `group_peak_usage_kb` / `free_floor_kb` /
          `throttled_steps` / `high_events` / `reclaimed_file_kb` / `swapped_kb` / `total_reclaimed_kb` /
          `compress_ms` / `swap_cost_some` / `psi_peak_some_avg10` / `oom_kills` / `zram_peak_kb` / `swap_in_kb` /
          `swap_in_ms` / `swap_in_cost_some` / `total_swap_ms`）；未知指标（含网格规范轴名）报
          `未知的 MemcgCostBenefitRow 指标 '...'`；
        - `where` 为空（`None` / 空序列 / 空迭代器）→ `ValueError("filter_grid 至少需要一个指标条件（where）")`；
        - 返回**新的** `MemcgCostBenefitReport`：`rows` 保序复用满足条件的行对象，`grid` = 子网格（`points` 与
          保留行 1:1 逐 id 复用、`axis_names` 保留、`axis_values` 收窄）；`REPORT_FIELD_AXES` 的轴元组属性与带组名
          的 `high_kb` 按保留行收窄（未扫描的轴仍为 `()`），`group` 等其余属性不变；原报告不被修改；
        - 过滤后没有任何行 → `ValueError`：`按指标条件 oom_kills >= 1 过滤后没有任何行（当前报告共 12 行）`
          （布尔组合用 `memcg_global_filter.describe_filter` 格式化）；
          子报告上 `find / pareto / score / grid.*` 照常可用。
        """
        expr = check_filter_expr(where)
        kept = filter_by_metrics(
            list(zip(self.rows, self.grid.points)),
            expr,
            metric_getter=lambda pair, name: _view_metric(_row_view(pair[0]), name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        if not kept:
            raise ValueError(
                f"按指标条件 {describe_filter(expr)} 过滤后没有任何行（当前报告共 {len(self.rows)} 行）"
            )
        kept_rows = tuple(row for row, _point in kept)
        kept_points = tuple(point for _row, point in kept)
        narrowed = narrow_axis_values(
            self.grid.axis_names, self.grid.axis_values, kept_points
        )
        grid_sub = replace(self.grid, axis_values=narrowed, points=kept_points)
        updates: Dict[str, Any] = {}
        for field_name, axis in REPORT_FIELD_AXES.items():
            if axis in narrowed:
                updates[field_name] = narrowed[axis]
        high_axis = HIGH_KB_AXIS_TEMPLATE.format(group=self.group)
        if high_axis in narrowed:
            updates["high_kb"] = narrowed[high_axis]
        return replace(self, grid=grid_sub, rows=kept_rows, **updates)

    def top_grid(self, metric: Any, n: int, *, maximize: bool = False) -> "MemcgCostBenefitReport":
        """按行级数值指标排序取前 N 名的子报告（7.44，闭合 7.43 报告 §6 遗留「`filter_grid` 无排序 Top-N」）。

        - `metric`：指标名 = `_row_summary(row)` 的 20 个键（与 `pareto / score / filter_grid` 的 `_view_metric`
          同一口径：`group_peak_usage_kb` / `free_floor_kb` / `throttled_steps` / `compress_ms` / `swapped_kb` /
          `total_reclaimed_kb` / `oom_kills` / `total_swap_ms` 等）；未知指标（含网格规范轴名）报
          `未知的 MemcgCostBenefitRow 指标 '...'`；
        - `n`：取前几名，必须是 `>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于行数时
          返回全部行的全排序（不报错）；
        - `maximize`：默认 `False` 越小越好（与 `best(minimize=True)` / `pareto` / `score` 同一默认方向），
          `True` 越大越好（如按 `free_floor_kb` / `total_reclaimed_kb` 取收益最大的前 N 行）；非 bool 报
          `maximize 必须是 bool，得到 ...`；
        - 取值口径：某行为 `None` 报 `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与
          `whatif_query` 逐字一致）；`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`；未知指标 / 非数值按 `_view_metric`；
        - 稳定排序：取值并列时保持原报告顺序；返回**新的** `MemcgCostBenefitReport`：`rows` 按**排名顺序**（最优在前）
          复用原不可变行对象、`grid` = 子网格（`points` 与保留行 1:1 逐 id 复用、`axis_names` 保留、`axis_values`
          收窄）、`REPORT_FIELD_AXES` 的轴元组属性与带组名的 `high_kb` 按保留行收窄（未扫描的轴仍为 `()`），`group`
          等其余属性不变；原报告不被修改；
        - 常与 `filter_grid` 连用（先布尔过滤再排序取头部）；子报告上 `find / pareto / score / grid.* /
          filter_grid / top_grid` 照常可用。实现委托 `whatif_query.top_points`。
        7.65：`metric` 还可传排序键表达式节点（`memcg_global_filter` 的十类节点：`MetricBinary` / `MetricCall` / `MetricNeg` 与七类聚合节点，
        可任意嵌套，如 `avg_by("group.bg.high_kb", "total_reclaimed_kb")`、`quantile_by("group.bg.high_kb", "total_reclaimed_kb", 90)`、
        `avg_by("group.bg.high_kb", "total_reclaimed_kb") - "total_reclaimed_kb"`）；表达式键在**整份报告的候选点集**（全部 `(行, 点)` 对）上求值：
        行指标经 `_view_metric(_row_view(row), name)`、分组轴读 `point.params[轴名]`（`axis_getter=lambda pair, axis: point_axis(pair[1], axis)`）；
        折成指标名的节点与直接传指标名同序、折成常量的节点每行同值稳定保序；表达式键报错主语是归一后的指标名或表达式描述。
        """
        ranked = top_points(
            list(zip(self.rows, self.grid.points)),
            metric,
            n,
            maximize=maximize,
            metric_value=lambda pair, name: _view_metric(_row_view(pair[0]), name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        kept_rows = tuple(row for (row, _point), _value in ranked)
        kept_points = tuple(point for (_row, point), _value in ranked)
        narrowed = narrow_axis_values(
            self.grid.axis_names, self.grid.axis_values, kept_points
        )
        grid_sub = replace(self.grid, axis_values=narrowed, points=kept_points)
        updates: Dict[str, Any] = {}
        for field_name, axis in REPORT_FIELD_AXES.items():
            if axis in narrowed:
                updates[field_name] = narrowed[axis]
        high_axis = HIGH_KB_AXIS_TEMPLATE.format(group=self.group)
        if high_axis in narrowed:
            updates["high_kb"] = narrowed[high_axis]
        return replace(self, grid=grid_sub, rows=kept_rows, **updates)


    # ---------- 7.46：多指标字典序 Top-N 与按轴分组每组 Top-N（top_grid 的排序侧增强） ----------
    def top_grid_multi(
        self, metrics: Any, n: int, *, maximize: Any = ()
    ) -> "MemcgCostBenefitReport":
        """按多个行级数值指标做字典序排序取前 N 名的子报告（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 单指标无多指标字典序」）。

        - `metrics`：非空指标名序列（字典序：先比第 1 个，相等再比下一个），每个名字口径同 `top_grid`（`_view_metric(
          _row_view(row), name)`：`_row_summary` 的 20 键如 `free_floor_kb` / `compress_ms` / `total_reclaimed_kb` /
          `throttled_steps` / `group_peak_usage_kb`；未知指标（含网格规范轴名）报 `未知的 MemcgCostBenefitRow 指标 '...'`）；
          传单个字符串报 `metrics 必须是指标名序列（如 [...]），不能只传一个字符串 '...'`；空序列报 `metrics 不能为空`；
          某项不是非空字符串报 `metrics 里的每个指标名必须是非空字符串，得到 ...`；重复指标报 `metrics 不能有重复指标 '...'`；
        - `maximize`：指标名序列或单个指标名（默认 `()` = 全部越小越好；与 `pareto` / `score` 同一约定），列在其中的
          指标越大越好；非序列 / 含 bool 等报 `maximize 必须是指标名序列或单个指标名，得到 ...`，某项不是非空字符串
          报 `maximize 里的每个指标名必须是非空字符串，得到 ...`，含不在 `metrics` 里的指标报
          `maximize 含有不在 metrics 中的指标: '...'`；
        - `n`：`>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于行数时返回全部行的全排序；
        - 校验顺序：`metrics` → `maximize` → `n` → 无行 `points 不能为空` → 逐个指标取值校验；并列稳定：整个指标向量
          完全并列时保持原报告顺序；单指标、`maximize=()` 时与 `top_grid(metric, n, maximize=False)` 同序；
        - 返回**新的** `MemcgCostBenefitReport`：`rows` 与 `grid.points` 按**排名顺序** 1:1 逐 id 复用、`grid.axis_values`
          与 `REPORT_FIELD_AXES` 轴元组属性及带组名的 `high_kb` 按保留行收窄（未扫描的轴仍为 `()`）、`group` 等其余属性
          不变；原报告不被修改。实现委托 `whatif_query.top_points_multi`（见 knowledge/04 4.31 节）。
        7.65：`metrics` 每项还可为排序键表达式节点（与 `top_grid` 同一节点口径，整列在整份报告的 `(行, 点)` 上求值、分组轴读点参数），
        `maximize` 每项同理且可直接传单个节点（如 `maximize=[avg_by("group.bg.high_kb", "total_reclaimed_kb")]`）；节点先归一，
        折成指标名 / 常量的节点与同值字符串 / 常量同口径去重（`[total_reclaimed_kb + 0, "total_reclaimed_kb"]` 报重复）。
        """
        ranked = top_points_multi(
            list(zip(self.rows, self.grid.points)),
            metrics,
            n,
            maximize=maximize,
            metric_value=lambda pair, name: _view_metric(_row_view(pair[0]), name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return self._subreport([(row, point) for (row, point), _values in ranked])

    def top_grid_by(
        self, group_by: Sequence[str], metric: Any, n: int, *, maximize: bool = False
    ) -> "MemcgCostBenefitReport":
        """按网格轴分组、每组内按单个行级指标取前 N 名的子报告（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 无分组 Top-N」）。

        - `group_by`：非空轴名序列（可一个轴如 `["group.bg.high_kb"]`，或多个轴；轴写法同 `memcg_whatif.parse_axis`，
          经 `canonical_axis_name` 归一）；规则同 `pivot_n`：传单个字符串 / bytes / 映射 / 非可迭代报
          `group_by 必须是轴名序列（如 [...]），不能只传一个字符串 '...'` / `group_by 必须是轴名序列，得到 ...`，空序列
          `group_by 不能为空`，每个轴名必须是非空字符串（否则 `group_by 里的每个轴名必须是非空字符串，得到 ...`），未知轴
          `未知轴 '...'（本网格的轴: ...）` / `无法识别的轴名 ...`，归一后重复 `group_by 需要 N 个不同的轴（'...' 重复）`；
        - `metric` / `maximize` / `n` 口径同 `top_grid`（单指标、默认越小越好、`maximize` 必须是 bool、`n >= 1` 的 int）；
          校验顺序：`metric` → `maximize` → `n` → `group_by` → `points` 不能为空；
        - 分组与顺序：分组键 = 行所在网格点在 `group_by` 各轴上的取值元组；各组按 `group_by` 轴顺序对 `axis_values` 做
          笛卡尔展开（第 1 个轴最外层）依次输出、没有点的组跳过；组内按 `_view_metric(_row_view(row), metric)` 稳定排序
          取前 `min(n, 组内行数)` 名；
        - 返回**新的** `MemcgCostBenefitReport`：`rows` 与 `grid.points` 按上述顺序 1:1 逐 id 复用、`grid.axis_values` 与
          `REPORT_FIELD_AXES` 轴元组属性及带组名 `high_kb` 按保留行收窄、其余属性不变；原报告不被修改。实现委托
          `whatif_query.top_points_by_group`（见 knowledge/04 4.31 节）。
        7.65：`metric` 还可传排序键表达式节点；表达式里的聚合 / 分组 / 嵌套聚合在**每个组自己的行集**上求值（候选点集 = 该组内的
        `(行, 点)` 对，组内只有 1 行时分组聚合即该行自身取值），不是整份报告口径。
        """
        row_by_point_id = {
            id(point): row for row, point in zip(self.rows, self.grid.points)
        }
        ranked = top_points_by_group(
            self.grid.points,
            metric,
            n,
            group_by,
            axis_names=self.grid.axis_names,
            axis_values=self.grid.axis_values,
            canonicalize=canonical_axis_name,
            maximize=maximize,
            metric_value=lambda point, name: _view_metric(
                _row_view(row_by_point_id[id(point)]), name
            ),
        )
        return self._subreport(
            [(row_by_point_id[id(point)], point) for point, _value in ranked]
        )

    def _subreport(
        self, kept_pairs: Sequence[Tuple[MemcgCostBenefitRow, MemcgWhatIfPoint]]
    ) -> "MemcgCostBenefitReport":
        """把按序复用的 `(row, point)` 列表收成新的子报告（7.46：`top_grid_multi` / `top_grid_by` 共用）。"""
        kept_rows = tuple(row for row, _point in kept_pairs)
        kept_points = tuple(point for _row, point in kept_pairs)
        narrowed = narrow_axis_values(
            self.grid.axis_names, self.grid.axis_values, kept_points
        )
        grid_sub = replace(self.grid, axis_values=narrowed, points=kept_points)
        updates: Dict[str, Any] = {}
        for field_name, axis in REPORT_FIELD_AXES.items():
            if axis in narrowed:
                updates[field_name] = narrowed[axis]
        high_axis = HIGH_KB_AXIS_TEMPLATE.format(group=self.group)
        if high_axis in narrowed:
            updates["high_kb"] = narrowed[high_axis]
        return replace(self, grid=grid_sub, rows=kept_rows, **updates)


def _row_from_point(
    point: MemcgWhatIfPoint, group: str, base_config: MemcgConfig
) -> MemcgCostBenefitRow:
    """把一个网格点展开成 `MemcgCostBenefitRow`（未扫的可选轴取 `base_config` 的值）。"""
    params = point.params
    summary = point.summary
    prefix = f"group.{group}."
    return MemcgCostBenefitRow(
        high_kb=params[f"group.{group}.high_kb"],
        zram_limit_kb=params[ZRAM_LIMIT_AXIS],
        group_peak_usage_kb=summary[f"{prefix}peak_usage_kb"],
        free_floor_kb=summary["free_floor_kb"],
        throttled_steps=summary[f"{prefix}throttled_steps"],
        high_events=summary[f"{prefix}high_events"],
        reclaimed_file_kb=summary[f"{prefix}reclaimed_file_kb"],
        swapped_kb=summary[f"{prefix}swapped_kb"],
        compress_ms=summary[f"{prefix}compress_ms"],
        swap_cost_some=summary[f"{prefix}swap_cost_some"],
        psi_peak_some_avg10=summary[f"{prefix}psi_peak_some_avg10"],
        oom_kills=summary["oom_kills_total"],
        zram_peak_kb=summary["zram_peak_kb"],
        compress_ms_per_mb=params.get(
            COMPRESS_MS_AXIS, base_config.compress_ms_per_mb
        ),
        compress_ratio=params.get(COMPRESS_RATIO_AXIS, base_config.compress_ratio),
        swap_in_kb=summary[f"{prefix}swap_in_kb"],
        swap_in_ms=summary[f"{prefix}swap_in_ms"],
        swap_in_cost_some=summary[f"{prefix}swap_in_cost_some"],
        swap_in_kb_per_group_per_step=params.get(
            SWAP_IN_BUDGET_AXIS, base_config.swap_in_kb_per_group_per_step
        ),
        swap_in_decompress_ms_per_mb=params.get(
            SWAP_IN_DECOMPRESS_AXIS, base_config.swap_in_decompress_ms_per_mb
        ),
        swap_in_cost_some_per_mb=params.get(
            SWAP_IN_COST_SOME_AXIS, base_config.swap_in_cost_some_per_mb
        ),
    )


def run_memcg_cost_benefit_scan(
    base_groups: Sequence[MemcgGroupConfig],
    members_factory: Callable[[], Iterable[MemcgMember]],
    steps: Iterable[Tuple[int, Sequence[MemcgCharge]]],
    *,
    group: str,
    high_kb: Sequence[int] = DEFAULT_HIGH_KB,
    zram_limit_kb: Sequence[int] = DEFAULT_ZRAM_LIMIT_KB,
    compress_ms_per_mb: Optional[Sequence[float]] = None,
    compress_ratio: Optional[Sequence[float]] = None,
    swap_in_kb_per_group_per_step: Optional[Sequence[int]] = None,
    swap_in_decompress_ms_per_mb: Optional[Sequence[float]] = None,
    swap_in_cost_some_per_mb: Optional[Sequence[float]] = None,
    config: Optional[MemcgConfig] = None,
    free_kb: int = 0,
    max_points: int = DEFAULT_MAX_POINTS,
) -> MemcgCostBenefitReport:
    """扫 `group.<组名>.high_kb × memcg.zram_limit_kb`（可选追加换出 / 换入代价轴），展开成代价-收益账本。

    - `group`：被扫限额的组名，必须出现在 `base_groups` 里（否则 `ValueError("未知的组: ...")`）；
    - `high_kb` / `zram_limit_kb`：两个必扫轴的取值序列（默认 `(0, 1 000, 1 600)` / `(0, 1 000)`），
      空序列 → `ValueError("<名> 不能为空")`；
    - `compress_ms_per_mb` / `compress_ratio`：可选代价 / 配置轴（`None` = 不扫，所有行取 `config` 的基准值；
      空序列 → `ValueError`）；`swap_in_kb_per_group_per_step` / `swap_in_decompress_ms_per_mb` /
      `swap_in_cost_some_per_mb`：4.7 的可选换入轴（`None` = 不扫、行里取 `config` 的基准值；空序列 →
      `ValueError("<名> 不能为空")`）；轴顺序固定：`high_kb → zram_limit_kb → [compress_ms_per_mb] →
      [compress_ratio] → [swap_in_kb_per_group_per_step] → [swap_in_decompress_ms_per_mb] →
      [swap_in_cost_some_per_mb]`；其余校验（空轴、未知组、非法组合 `参数组合 {...} 非法: ...`、超 `max_points`）
      由 `run_memcg_grid` 给出；
    - 底层回放仍是 `run_memcg_grid`（每点新建成员账本、回放同一 `steps`），结果放在 `report.grid`。
    """
    base_names = [g.name for g in base_groups]
    if group not in base_names:
        raise ValueError(f"未知的组: {group!r}（可用的组: {', '.join(base_names)}）")
    highs = tuple(high_kb)
    if not highs:
        raise ValueError("high_kb 不能为空")
    zrams = tuple(zram_limit_kb)
    if not zrams:
        raise ValueError("zram_limit_kb 不能为空")
    cost_values: Optional[Tuple[float, ...]] = None
    if compress_ms_per_mb is not None:
        cost_values = tuple(compress_ms_per_mb)
        if not cost_values:
            raise ValueError("compress_ms_per_mb 不能为空")
    ratio_values: Optional[Tuple[float, ...]] = None
    if compress_ratio is not None:
        ratio_values = tuple(compress_ratio)
        if not ratio_values:
            raise ValueError("compress_ratio 不能为空")
    budget_values: Optional[Tuple[int, ...]] = None
    if swap_in_kb_per_group_per_step is not None:
        budget_values = tuple(swap_in_kb_per_group_per_step)
        if not budget_values:
            raise ValueError("swap_in_kb_per_group_per_step 不能为空")
    decompress_values: Optional[Tuple[float, ...]] = None
    if swap_in_decompress_ms_per_mb is not None:
        decompress_values = tuple(swap_in_decompress_ms_per_mb)
        if not decompress_values:
            raise ValueError("swap_in_decompress_ms_per_mb 不能为空")
    in_some_values: Optional[Tuple[float, ...]] = None
    if swap_in_cost_some_per_mb is not None:
        in_some_values = tuple(swap_in_cost_some_per_mb)
        if not in_some_values:
            raise ValueError("swap_in_cost_some_per_mb 不能为空")

    axes: Dict[str, Sequence[Any]] = {
        HIGH_KB_AXIS_TEMPLATE.format(group=group): highs,
        ZRAM_LIMIT_AXIS: zrams,
    }
    if cost_values is not None:
        axes[COMPRESS_MS_AXIS] = cost_values
    if ratio_values is not None:
        axes[COMPRESS_RATIO_AXIS] = ratio_values
    if budget_values is not None:
        axes[SWAP_IN_BUDGET_AXIS] = budget_values
    if decompress_values is not None:
        axes[SWAP_IN_DECOMPRESS_AXIS] = decompress_values
    if in_some_values is not None:
        axes[SWAP_IN_COST_SOME_AXIS] = in_some_values

    grid = run_memcg_grid(
        base_groups,
        members_factory,
        steps,
        axes,
        config=config,
        free_kb=free_kb,
        max_points=max_points,
    )
    base_config = config if config is not None else MemcgConfig()
    rows = tuple(
        _row_from_point(point, group, base_config) for point in grid.points
    )
    return MemcgCostBenefitReport(
        group=group,
        grid=grid,
        high_kb=highs,
        zram_limit_kb=zrams,
        rows=rows,
        compress_ms_per_mb=cost_values if cost_values is not None else (),
        compress_ratio=ratio_values if ratio_values is not None else (),
        swap_in_kb_per_group_per_step=budget_values if budget_values is not None else (),
        swap_in_decompress_ms_per_mb=(
            decompress_values if decompress_values is not None else ()
        ),
        swap_in_cost_some_per_mb=(
            in_some_values if in_some_values is not None else ()
        ),
    )
