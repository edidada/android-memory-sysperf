"""代价-收益联合扫描预设：`some_threshold × swap_cost_some_per_mb`（可加 zram / 反压余量 / `swap_in.*` / `swap_in_heat.*` / `zram_compress.*` 轴，含 `zram_compress.some_per_compress_ms` 压缩 CPU → some 反馈轴）的帕累托网格。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md` 第 7.10、7.12、7.14、7.15、7.16、7.18、7.20、7.21、7.22 节。

第 7.8 节的 `lmkd_whatif.run_grid` 是通用笛卡尔积扫描；调 PSI 反压时最常问的一个具体问题是：
**「把 some_threshold 调低换来更低的 some 峰值，要付出多少换出压缩代价？把换出代价系数算进来之后，这个收益还剩多少？」**
本模块把这个问题的网格、字段提取与多指标帕累托前沿做成一个可单测、可微基准的预设：

- 轴固定为 `backpressure.some_threshold`（反压触发阈值）× `swap_cost.swap_cost_some_per_mb`（换出代价系数，
  配合 `base.swap_cost` 的 `compress_ms_per_mb` 与 `scope`），并可选追加三个轴（按此顺序，前两轴保持在外层）：
  `backpressure.target_margin_kb`（反压余量，7.12 节）、`sim.zram_limit_kb`（zram 上限）、
  `sim.compress_ratio`（压缩比）；
- 再可选追加四个换入轴（7.16 节，接在 `sim.compress_ratio` 之后，按此顺序）：
  `swap_in.page_kb`（页大小，只改 `swap_in_pages` 口径）、`swap_in.fault_kb_per_step`（每步换入预算）、
  `swap_in.decompress_ms_per_mb`（解压耗时系数）、`swap_in.cost_some_per_mb`（换入 some 代价系数）；
  任一换入轴传入时要求 `base.swap_in` 非 None（`SwapInConfig`），否则 `run_grid` 抛
  `swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）`；
- 再可选追加两个热度换入轴（7.18 节，接在 `swap_in.cost_some_per_mb` 之后，按此顺序）：
  `swap_in_heat.decay`（每步热度保留系数）、`swap_in_heat.fault_rate`（满热进程每步最多换回其 zram
  原始匿名页的比例）；任一热度轴传入时要求 `base.swap_in_heat` 非 None（`SwapInHeatConfig`），否则 `run_grid`
  抛 `swap_in_heat.* 轴需要 base 配置已设置 swap_in_heat（SwapInHeatConfig）`；热度模式是事件驱动的，
  `steps` 需用三元组 `(ts_ms, alloc_kb, accesses)`（7.18 节）带访问事件才能换入；
- 再可选追加六个 zram 非线性压缩轴（7.20 节五个 + 7.22 节 `some_per_compress_ms`，接在
  `swap_in_heat.fault_rate` 之后，按此顺序）：`zram_compress.order`（换出排序 `"adj"` / `"cost"`）、
  `zram_compress.compress_ms_per_mb`、`zram_compress.incompressible_ms_per_mb`、
  `zram_compress.decompress_ms_per_mb`、`zram_compress.copy_ms_per_mb`、
  `zram_compress.some_per_compress_ms`（7.22 节：压缩耗时反馈到 PSI some 的系数，扫出 > 0 的值时还要求
  `base.psi` 非 None，否则该组合被 `run_grid` 包成 `参数组合 {...} 非法: zram_compress.some_per_compress_ms > 0
  需要同时启用 psi（...）`）；任一 zram 压缩轴传入时要求 `base.zram_compress` 非 None
  （`ZramCompressConfig`），否则 `run_grid` 抛
  `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`；
- `CostBenefitRow` 把每个点的 `summary()` 里代价 / 收益相关的字段展开成一行：
  收益侧 `peak_some`（some 峰值，越低越好）、`swapped_kb` / `backpressure_swapped_kb` / `reclaimed_file_kb`；
  代价侧 `compress_ms`（`swap_compress_ms` 全部换出压缩耗时）、`backpressure_compress_ms`（反压部分）、`kills`；
  zram 侧 `zram_limit_kb` / `compress_ratio`（本点轴取值，未扫该轴时取 `base` 值）、`zram_peak_kb` / `zram_used_kb`；
  swap-in 侧（第 7.14 节，`base.swap_in` 启用且发生换入时非零）`swap_in_kb` / `swap_in_pages` / `swap_in_ms` /
  `swap_in_cost_some` / `swap_in_steps`（来自 `summary()` 同名键，未启用时恒为 0）；行末另存本点四个
  `swap_in_*` 轴快照（`swap_in_page_kb / swap_in_fault_kb_per_step / swap_in_decompress_ms_per_mb /
  swap_in_cost_some_per_mb`，未扫该轴时取 `base.swap_in` 的值，`base.swap_in is None` 时取 `SwapInConfig()` 默认值）；
  热度侧（第 7.18 节）`swap_in_heat_peak`（`summary()["swap_in_heat_peak"]`，未开热度模式恒 0.0）与两个
  `swap_in_heat_*` 轴快照（`swap_in_heat_decay / swap_in_heat_fault_rate`，未扫该轴时取 `base.swap_in_heat`
  的值，`base.swap_in_heat is None` 时取 `SwapInHeatConfig()` 默认值 0.5 / 0.5）；
  zram 非线性压缩侧（第 7.20 节）`zram_compress_ms`（`summary()["zram_compress_ms"]`，非线性压缩耗时合计）与
  `zram_decompress_ms`（`summary()["zram_decompress_ms"]`，换入解压 + 拷贝耗时合计）与
  `zram_compress_cost_some`（7.22 节，`summary()["zram_compress_cost_some"]`，压缩耗时折成 some 的累计增量），
  未设 `base.zram_compress` 时三者恒 0.0；行末另存本点六个 zram 压缩轴快照（`zram_compress_order /
  zram_compress_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb /
  zram_compress_decompress_ms_per_mb / zram_compress_copy_ms_per_mb / zram_compress_some_per_compress_ms`，
  未扫该轴时取 `base.zram_compress` 的值，`base.zram_compress is None` 时取 `ZramCompressConfig()` 默认值
  `"adj"` / 0.0 / 0.0 / 0.0 / 0.0 / 0.0）；
- `CostBenefitReport.pareto(metrics, maximize=())` 求多指标帕累托前沿（默认所有指标按「越小越好」，
  `maximize` 里的指标「越大越好」；不被任何其他点支配）——直接委托公共查询层 `whatif_query.pareto`；
- `CostBenefitReport.score(weights, *, maximize=())` 对行做 min–max 归一化加权评分排名——直接委托
  `whatif_query.score`（与 `lmkd_whatif` / `memcg_whatif` / `memcg_cost_benefit` 同一份实现，报错文案与边界一致，
  见 knowledge/12 7.15 节及其补记）；
- `report.grid` 仍是 `WhatIfResult`，可继续用 `marginal` / `pivot` / `pivot3` 查主效应与交互。
- 7.42 新增 `CostBenefitReport.filter_grid(where)`：按行级派生指标（`CostBenefitRow` 数值字段 / 属性，与
  `_row_metric` 同口径）AND 过滤出子报告——`rows` 与 `grid.points` 按 1:1 逐 id 复用，`grid.axis_values` 与
  `REPORT_FIELD_AXES` 对应的轴元组属性收窄，空 `where` / 空结果 / 未知指标 / 非数值字段各有 `ValueError`
  （见 knowledge/04 4.27 节）；7.43 起 `where` 支持 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` 与
  `MetricAll` / `MetricAny` / `MetricNot` 的布尔组合嵌套（见 knowledge/04 4.28 节）；7.44 起另有
  `top_grid(metric, n, *, maximize=False)`：按行级数值指标稳定排序取前 N 名的子报告（`rows` / `grid.points` 按排名
  顺序 1:1 复用、`REPORT_FIELD_AXES` 轴元组属性与 `grid.axis_values` 收窄；委托 `whatif_query.top_points`，
  见 knowledge/04 4.29 节）。；7.46 另有 `top_grid_multi(metrics, n, *, maximize=())`（多指标字典序 Top-N）与 `top_grid_by(group_by, metric, n, *, maximize=False)`（按轴分组每组 Top-N），见 knowledge/04 4.31 节）。

约束（`ValueError`）：`base.psi_backpressure` 与 `base.swap_cost` 必须都已设置；各取值序列不能为空；
点数上限沿用 `lmkd_whatif.run_grid` 的 `max_points`（默认 256），非法组合以 `参数组合 {...} 非法:` 报出。
所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .lmkd_whatif import WhatIfPoint, WhatIfResult, canonical_axis_name, run_grid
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
from .reclaim_sim import SimConfig, SimProcess
from .swapin import SwapInConfig
from .swapin_heat import SwapInHeatConfig
from .zram_compress import ZramCompressConfig
from .whatif_query import (
    pareto as pareto_query,
    score as score_query,
    top_points,
    top_points_by_group,
    top_points_multi,
)

# 预设网格默认取值：反压阈值降到 6.0（走查 E 口径）/ 10.0 / 20.0；代价系数 0 / 1.28 / 2.56
DEFAULT_SOME_THRESHOLDS: Tuple[float, ...] = (6.0, 10.0, 20.0)
DEFAULT_SWAP_COST_SOME_PER_MB: Tuple[float, ...] = (0.0, 1.28, 2.56)

# 默认帕累托指标（CostBenefitRow 字段名，全部按越小越好）：some 峰值 + 反压压缩耗时 + kill 次数
PARETO_METRICS: Tuple[str, ...] = (
    "peak_some",
    "backpressure_compress_ms",
    "kills",
)

# 收益侧 / 代价侧字段名（文档与查询用）
BENEFIT_METRICS: Tuple[str, ...] = (
    "reclaimed_file_kb",
    "swapped_kb",
    "backpressure_swapped_kb",
    "backpressure_steps",
)
COST_METRICS: Tuple[str, ...] = (
    "peak_some",
    "compress_ms",
    "backpressure_compress_ms",
    "swap_in_ms",
    "swap_in_cost_some",
    "kills",
    "zram_compress_ms",
    "zram_decompress_ms",
    # 7.22：压缩 CPU → some 反馈代价（summary()["zram_compress_cost_some"]）
    "zram_compress_cost_some",
)

SOME_THRESHOLD_AXIS = "backpressure.some_threshold"
SWAP_COST_AXIS = "swap_cost.swap_cost_some_per_mb"
TARGET_MARGIN_AXIS = "backpressure.target_margin_kb"
ZRAM_LIMIT_AXIS = "sim.zram_limit_kb"
COMPRESS_RATIO_AXIS = "sim.compress_ratio"
SWAP_IN_PAGE_AXIS = "swap_in.page_kb"
SWAP_IN_FAULT_AXIS = "swap_in.fault_kb_per_step"
SWAP_IN_DECOMPRESS_AXIS = "swap_in.decompress_ms_per_mb"
SWAP_IN_COST_SOME_AXIS = "swap_in.cost_some_per_mb"
SWAP_IN_HEAT_DECAY_AXIS = "swap_in_heat.decay"
SWAP_IN_HEAT_FAULT_RATE_AXIS = "swap_in_heat.fault_rate"
ZRAM_COMPRESS_ORDER_AXIS = "zram_compress.order"
ZRAM_COMPRESS_COMPRESS_AXIS = "zram_compress.compress_ms_per_mb"
ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS = "zram_compress.incompressible_ms_per_mb"
ZRAM_COMPRESS_DECOMPRESS_AXIS = "zram_compress.decompress_ms_per_mb"
ZRAM_COMPRESS_COPY_AXIS = "zram_compress.copy_ms_per_mb"
# 7.22：zram 压缩 CPU 代价反馈成 PSI some 的系数（第 15 个可选轴）
ZRAM_COMPRESS_SOME_AXIS = "zram_compress.some_per_compress_ms"

# report.find 里按固定顺序列出 / 补全的「可选轴」（行字段名 = 去掉前缀后的轴名）
OPTIONAL_AXES: Tuple[str, ...] = (
    "target_margin_kb",
    "zram_limit_kb",
    "compress_ratio",
    "swap_in_page_kb",
    "swap_in_fault_kb_per_step",
    "swap_in_decompress_ms_per_mb",
    "swap_in_cost_some_per_mb",
    "swap_in_heat_decay",
    "swap_in_heat_fault_rate",
    "zram_compress_order",
    "zram_compress_compress_ms_per_mb",
    "zram_compress_incompressible_ms_per_mb",
    "zram_compress_decompress_ms_per_mb",
    "zram_compress_copy_ms_per_mb",
    # 7.22：zram 压缩 CPU → some 反馈系数轴（可选轴 14 → 15）
    "zram_compress_some_per_compress_ms",
)

# 7.42：报告的轴元组字段名 → 网格规范轴名（`filter_grid` 收窄属性时用；顺序 = CostBenefitReport 字段声明顺序）
REPORT_FIELD_AXES: Dict[str, str] = {
    "some_thresholds": SOME_THRESHOLD_AXIS,
    "swap_cost_some_per_mb": SWAP_COST_AXIS,
    "target_margin_kb": TARGET_MARGIN_AXIS,
    "zram_limit_kb": ZRAM_LIMIT_AXIS,
    "compress_ratio": COMPRESS_RATIO_AXIS,
    "swap_in_page_kb": SWAP_IN_PAGE_AXIS,
    "swap_in_fault_kb_per_step": SWAP_IN_FAULT_AXIS,
    "swap_in_decompress_ms_per_mb": SWAP_IN_DECOMPRESS_AXIS,
    "swap_in_cost_some_per_mb": SWAP_IN_COST_SOME_AXIS,
    "swap_in_heat_decay": SWAP_IN_HEAT_DECAY_AXIS,
    "swap_in_heat_fault_rate": SWAP_IN_HEAT_FAULT_RATE_AXIS,
    "zram_compress_order": ZRAM_COMPRESS_ORDER_AXIS,
    "zram_compress_compress_ms_per_mb": ZRAM_COMPRESS_COMPRESS_AXIS,
    "zram_compress_incompressible_ms_per_mb": ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS,
    "zram_compress_decompress_ms_per_mb": ZRAM_COMPRESS_DECOMPRESS_AXIS,
    "zram_compress_copy_ms_per_mb": ZRAM_COMPRESS_COPY_AXIS,
    "zram_compress_some_per_compress_ms": ZRAM_COMPRESS_SOME_AXIS,
}


@dataclass(frozen=True)
class CostBenefitRow:
    """网格里的一个点：`some_threshold × swap_cost_some_per_mb` 及其代价 / 收益指标。"""

    some_threshold: float
    swap_cost_some_per_mb: float
    peak_some: float  # psi_peak_some_avg10：some avg10 峰值（收益：越低越好）
    swapped_kb: int  # 总换出原始匿名页 kB（常规 + 反压）
    backpressure_swapped_kb: int  # 其中反压换出 kB
    reclaimed_file_kb: int  # 回收文件页 kB（常规 + 反压）
    compress_ms: float  # swap_compress_ms：按有效代价模型计入的全部压缩耗时（ms）
    backpressure_compress_ms: float  # 其中反压换出部分的压缩耗时（ms）
    kills: int  # 杀进程次数
    backpressure_steps: int  # 触发反压的步数
    target_margin_kb: int = 0  # 本点反压余量（未扫该轴时 = base.psi_backpressure.target_margin_kb）
    zram_limit_kb: int = 0  # 本点 zram 上限（未扫该轴时 = base.zram_limit_kb）
    compress_ratio: float = 2.0  # 本点压缩比（未扫该轴时 = base.compress_ratio）
    zram_peak_kb: int = 0  # 回放过程中 zram 占用峰值（summary()["zram_peak_kb"]）
    zram_used_kb: int = 0  # 回放结束时 zram 占用（summary()["zram_used_kb"]）
    swap_in_kb: int = 0  # 换入的原始匿名页合计 kB（summary()["swap_in_kb"]，未启用 swap_in 恒 0）
    swap_in_pages: int = 0  # 累计换入页数（pswpin 口径，summary()["swap_in_pages"]）
    swap_in_ms: float = 0.0  # 换入解压耗时合计 ms（summary()["swap_in_ms"]）
    swap_in_cost_some: float = 0.0  # 换入代价叠加到 some 的增量合计（summary()["swap_in_cost_some"]）
    swap_in_steps: int = 0  # 发生换入的步数（summary()["swap_in_steps"]）
    swap_in_page_kb: int = 4  # 本点换入页大小 kB（未扫 swap_in.page_kb 时取 base.swap_in / 默认 4）
    swap_in_fault_kb_per_step: int = 0  # 本点每步换入预算 kB（未扫该轴时取 base.swap_in / 默认 0）
    swap_in_decompress_ms_per_mb: float = 0.0  # 本点换入解压耗时系数（未扫该轴时取 base.swap_in / 默认 0.0）
    swap_in_cost_some_per_mb: float = 0.0  # 本点换入 some 代价系数（未扫该轴时取 base.swap_in / 默认 0.0）
    swap_in_heat_peak: float = 0.0  # 热度峰值（summary()["swap_in_heat_peak"]，未开热度模式恒 0.0）
    swap_in_heat_decay: float = 0.5  # 本点热度保留系数（未扫 swap_in_heat.decay 时取 base.swap_in_heat / 默认 0.5）
    swap_in_heat_fault_rate: float = 0.5  # 本点满热换入率（未扫该轴时取 base.swap_in_heat / 默认 0.5）
    # 7.20：zram 非线性压缩侧（来自 summary() 同名键；未设 base.zram_compress 恒 0.0）与 5 个轴快照
    zram_compress_ms: float = 0.0  # 非线性压缩耗时合计 ms（summary()["zram_compress_ms"]）
    zram_decompress_ms: float = 0.0  # 换入解压 + 拷贝耗时合计 ms（summary()["zram_decompress_ms"]）
    zram_compress_order: str = "adj"  # 本点换出排序（未扫该轴时取 base.zram_compress / 默认 "adj"）
    zram_compress_compress_ms_per_mb: float = 0.0  # 本点可压缩页压缩系数（未扫取 base.zram_compress / 默认 0.0）
    zram_compress_incompressible_ms_per_mb: float = 0.0  # 本点不可压缩页尝试压缩系数（同上）
    zram_compress_decompress_ms_per_mb: float = 0.0  # 本点可压缩页解压系数（同上）
    zram_compress_copy_ms_per_mb: float = 0.0  # 本点不可压缩页拷贝系数（同上）
    # 7.22：zram 压缩 CPU → some 反馈侧（来自 summary() 同名键；未设 base.zram_compress / 系数 0 恒 0.0）与第 6 个轴快照
    zram_compress_cost_some: float = 0.0  # 压缩耗时折成 some 的累计增量（summary()["zram_compress_cost_some"]）
    zram_compress_some_per_compress_ms: float = 0.0  # 本点压缩 CPU → some 反馈系数（未扫取 base.zram_compress / 默认 0.0）

    @property
    def total_reclaimed_kb(self) -> int:
        """总回收收益：回收文件页 + 换出原始匿名页（kB）。"""
        return self.reclaimed_file_kb + self.swapped_kb


def _row_metric(row: CostBenefitRow, name: str) -> float:
    """读取 `CostBenefitRow` 的指标值（供 `whatif_query.pareto / score` 使用）。

    指标名 = 行字段 / 属性（含 `total_reclaimed_kb`）；未知指标 `未知的 CostBenefitRow 指标 ...`，
    bool / 字符串 / None 等非数值 `指标 ... 不是数值: ...`（均为 `ValueError`）。
    """
    if not hasattr(row, name):
        raise ValueError(f"未知的 CostBenefitRow 指标 {name!r}")
    value = getattr(row, name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"指标 {name!r} 不是数值: {value!r}")
    return float(value)


@dataclass(frozen=True)
class CostBenefitReport:
    """`run_cost_benefit_scan` 的返回值：原始网格 + 展开后的代价-收益行。

    可选轴字段只记录「本次扫描传入的取值序列」，未扫描的轴为 `()`（对应行字段取 `base` 的值）。
    """

    grid: WhatIfResult
    some_thresholds: Tuple[float, ...]
    swap_cost_some_per_mb: Tuple[float, ...]
    rows: Tuple[CostBenefitRow, ...]
    target_margin_kb: Tuple[int, ...] = ()
    zram_limit_kb: Tuple[int, ...] = ()
    compress_ratio: Tuple[float, ...] = ()
    swap_in_page_kb: Tuple[int, ...] = ()
    swap_in_fault_kb_per_step: Tuple[int, ...] = ()
    swap_in_decompress_ms_per_mb: Tuple[float, ...] = ()
    swap_in_cost_some_per_mb: Tuple[float, ...] = ()
    swap_in_heat_decay: Tuple[float, ...] = ()
    swap_in_heat_fault_rate: Tuple[float, ...] = ()
    zram_compress_order: Tuple[str, ...] = ()
    zram_compress_compress_ms_per_mb: Tuple[float, ...] = ()
    zram_compress_incompressible_ms_per_mb: Tuple[float, ...] = ()
    zram_compress_decompress_ms_per_mb: Tuple[float, ...] = ()
    zram_compress_copy_ms_per_mb: Tuple[float, ...] = ()
    # 7.22：压缩 CPU → some 反馈系数轴
    zram_compress_some_per_compress_ms: Tuple[float, ...] = ()

    def __len__(self) -> int:
        return len(self.rows)

    def find(
        self,
        some_threshold: float,
        swap_cost_some_per_mb: float,
        *,
        target_margin_kb: Optional[int] = None,
        zram_limit_kb: Optional[int] = None,
        compress_ratio: Optional[float] = None,
        swap_in_page_kb: Optional[int] = None,
        swap_in_fault_kb_per_step: Optional[int] = None,
        swap_in_decompress_ms_per_mb: Optional[float] = None,
        swap_in_cost_some_per_mb: Optional[float] = None,
        swap_in_heat_decay: Optional[float] = None,
        swap_in_heat_fault_rate: Optional[float] = None,
        zram_compress_order: Optional[str] = None,
        zram_compress_compress_ms_per_mb: Optional[float] = None,
        zram_compress_incompressible_ms_per_mb: Optional[float] = None,
        zram_compress_decompress_ms_per_mb: Optional[float] = None,
        zram_compress_copy_ms_per_mb: Optional[float] = None,
        zram_compress_some_per_compress_ms: Optional[float] = None,
    ) -> CostBenefitRow:
        """按 `(some_threshold, swap_cost_some_per_mb[, 15 个可选轴])` 查点。

        - 只给部分键时要求匹配唯一：无匹配抛 `KeyError`，匹配到多个点抛 `ValueError`
          （提示补全 `OPTIONAL_AXES` 里未给的轴，含 4 个 `swap_in_*` 轴、2 个 `swap_in_heat_*` 轴与
          6 个 `zram_compress_*` 轴，7.22 起含 `zram_compress_some_per_compress_ms`）。
        """
        wanted: Dict[str, Any] = {
            "some_threshold": some_threshold,
            "swap_cost_some_per_mb": swap_cost_some_per_mb,
        }
        optional_values: Dict[str, Any] = {
            "target_margin_kb": target_margin_kb,
            "zram_limit_kb": zram_limit_kb,
            "compress_ratio": compress_ratio,
            "swap_in_page_kb": swap_in_page_kb,
            "swap_in_fault_kb_per_step": swap_in_fault_kb_per_step,
            "swap_in_decompress_ms_per_mb": swap_in_decompress_ms_per_mb,
            "swap_in_cost_some_per_mb": swap_in_cost_some_per_mb,
            "swap_in_heat_decay": swap_in_heat_decay,
            "swap_in_heat_fault_rate": swap_in_heat_fault_rate,
            "zram_compress_order": zram_compress_order,
            "zram_compress_compress_ms_per_mb": zram_compress_compress_ms_per_mb,
            "zram_compress_incompressible_ms_per_mb": zram_compress_incompressible_ms_per_mb,
            "zram_compress_decompress_ms_per_mb": zram_compress_decompress_ms_per_mb,
            "zram_compress_copy_ms_per_mb": zram_compress_copy_ms_per_mb,
            "zram_compress_some_per_compress_ms": zram_compress_some_per_compress_ms,
        }
        for name in OPTIONAL_AXES:
            value = optional_values[name]
            if value is not None:
                wanted[name] = value
        matched = [
            row
            for row in self.rows
            if all(getattr(row, name) == value for name, value in wanted.items())
        ]
        if not matched:
            given = ", ".join(f"{name}={value!r}" for name, value in wanted.items())
            raise KeyError(f"没有 {given} 的点")
        if len(matched) > 1:
            rest = [name for name in OPTIONAL_AXES if name not in wanted]
            raise ValueError(
                f"{wanted} 匹配到 {len(matched)} 个点，请补全其余轴: {', '.join(rest)}"
            )
        return matched[0]

    def pareto(
        self,
        metrics: Any = PARETO_METRICS,
        *,
        maximize: Any = (),
    ) -> List[CostBenefitRow]:
        """多指标帕累托前沿（默认越小越好，`maximize` 里的指标越大越好），保持网格顺序。

        直接委托 `whatif_query.pareto`（与 `lmkd_whatif` / `memcg_whatif` / `memcg_cost_benefit` 同一份实现）：

        - 定义：`a` 支配 `b` ⇔ `a` 在所有 `metrics` 上都「不差于」`b`（越小越好时 `a <= b`，越大越好时
          `a >= b`），且至少一个指标严格更优；
        - 不被任何其他行支配的行进入前沿；指标向量完全相同的行只保留最先出现的那一行，避免重复；
        - `metrics` 为空 / `maximize` 含不在 `metrics` 里的指标 / 指标未知或非数值 → `ValueError`。

        7.66：`metrics` 每项与 `maximize` 每项还可为排序键表达式节点（十类，行字段名即指标名，如 `avg_by(轴, 指标)`、
        `指标 - avg_by(轴, 指标)`）：按 `(行, grid 点)` 对委托 `whatif_query.pareto`——指标名取行指标（旧路径），表达式节点经
        `sort_key_values` 在整个网格点上求逐点数值列（`axis_getter = point_axis(grid 点, 轴)`）；`maximize` 可直接传单个节点；
        返回前沿里的原 `row` 对象，保持行顺序。
        """
        pairs = (
            [(row, None) for row in self.rows]
            if self.grid is None
            else list(zip(self.rows, self.grid.points))
        )
        front = pareto_query(
            pairs,
            metrics,
            maximize=maximize,
            metric_value=lambda pair, name: _row_metric(pair[0], name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return [row for row, _point in front]

    def rows_by_threshold(self, some_threshold: float) -> List[CostBenefitRow]:
        """取某个 `some_threshold` 下的所有行（按 `swap_cost_some_per_mb` 顺序）；无匹配抛 KeyError。"""
        matched = [r for r in self.rows if r.some_threshold == some_threshold]
        if not matched:
            raise KeyError(f"没有 some_threshold={some_threshold!r} 的点")
        return matched

    def rows_by_zram_limit(self, zram_limit_kb: int) -> List[CostBenefitRow]:
        """取某个 `sim.zram_limit_kb` 下的所有行（保持网格顺序）；无匹配抛 KeyError。"""
        matched = [r for r in self.rows if r.zram_limit_kb == zram_limit_kb]
        if not matched:
            raise KeyError(f"没有 zram_limit_kb={zram_limit_kb!r} 的点")
        return matched

    def score(
        self,
        weights: Mapping[Any, float],
        *,
        maximize: Any = (),
    ) -> List[Tuple[CostBenefitRow, float]]:
        """多指标加权评分（指标名 = `CostBenefitRow` 字段 / 属性名），规则与 `WhatIfResult.score` 相同。

        直接委托 `whatif_query.score`（与 `lmkd_whatif` / `memcg_whatif` / `memcg_cost_benefit` 同一份实现）：

        - 默认所有指标「越小越好」：`norm = (x − min) / (max − min)`；列在 `maximize` 里的指标
          「越大越好」：`norm = (max − x) / (max − min)`；某指标在所有行上取值相同（`max == min`）→ `norm = 0.0`；
        - 得分越小越好：`score = round(Σ weight × norm, 6)`；返回 `[(row, score), ...]`，按 score 升序
          （稳定排序，并列保持网格顺序）；
        - 校验：`weights` 为空、权重非数值 / 为负、`maximize` 含不在 `weights` 里的指标、未知指标 → `ValueError`。

        7.66：`weights` 的键与 `maximize` 每项还可为排序键表达式节点（如 `avg_by(轴, 指标)`；节点可哈希直接作键）：按
        `(行, grid 点)` 对委托 `whatif_query.score`——权重校验 / 归一化 / 打分按归一后的键进行（重复键报 `weights 含有重复指标 ...`），
        表达式节点经 `sort_key_values` 在整个网格点上求逐点数值列（`axis_getter = point_axis(grid 点, 轴)`）；返回 `[(row, score)]`。
        """
        pairs = (
            [(row, None) for row in self.rows]
            if self.grid is None
            else list(zip(self.rows, self.grid.points))
        )
        ranked = score_query(
            pairs,
            weights,
            maximize=maximize,
            metric_value=lambda pair, name: _row_metric(pair[0], name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return [(row, value) for (row, _point), value in ranked]

    def filter_grid(self, where: Any = None) -> "CostBenefitReport":
        """按行级派生指标过滤出子报告（7.42；7.43 支持 all / any / not 布尔组合与嵌套）。

        - `where`：指标条件，写法与 `memcg_global_filter` 相同（`MetricWhere(metric, op, value)`，本模块亦导出
          同一 `MetricWhere` 与 `MetricAll / MetricAny / MetricNot`；三元组 `(metric, op, value)` / 映射
          `{"metric", "op", "value"}` / 布尔映射 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` / 它们的任意
          可迭代序列，序列是隐式 AND、保序短路）；运算符 ∈ `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`；
          入口校验用 `check_filter_expr`（嵌套层数上限 `FILTER_MAX_DEPTH = 32`）；
        - 指标名 = `CostBenefitRow` 的数值字段 / 属性（与 `pareto / score` 的 `_row_metric` 同一口径）：收益 / 代价
          指标（`peak_some` / `swapped_kb` / `backpressure_compress_ms` / `kills` / `total_reclaimed_kb` 等）与行上的
          轴快照字段（`some_threshold` / `swap_cost_some_per_mb` / `zram_limit_kb` / `compress_ratio` ...）；
          未知指标报 `未知的 CostBenefitRow 指标 '...'`，字符串字段（如 `zram_compress_order`）报
          `指标 'zram_compress_order' 不是数值: 'adj'`；不能拿网格规范轴名（如 `backpressure.some_threshold`）当指标名；
        - `where` 为空（`None` / 空序列 / 空迭代器）→ `ValueError("filter_grid 至少需要一个指标条件（where）")`；
        - 返回**新的** `CostBenefitReport`：`rows` 保序复用满足条件的行对象，`grid` = 子网格（`points` 与保留行
          1:1 逐 id 复用、`axis_names` 保留、`axis_values` 收窄）；`REPORT_FIELD_AXES` 里的轴元组属性按保留行
          收窄（未扫描的轴仍为 `()`），其余属性不变；原报告不被修改；
        - 过滤后没有任何行 → `ValueError`：`按指标条件 kills >= 1 过滤后没有任何行（当前报告共 4 行）`
          （布尔组合用 `memcg_global_filter.describe_filter` 格式化）；
          子报告上 `find / pareto / score / rows_by_threshold / rows_by_zram_limit / grid.*` 照常可用。
        """
        expr = check_filter_expr(where)
        kept = filter_by_metrics(
            list(zip(self.rows, self.grid.points)),
            expr,
            metric_getter=lambda pair, name: _row_metric(pair[0], name),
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
        return replace(self, grid=grid_sub, rows=kept_rows, **updates)

    def top_grid(self, metric: Any, n: int, *, maximize: bool = False) -> "CostBenefitReport":
        """按行级数值指标排序取前 N 名的子报告（7.44，闭合 7.43 报告 §6 遗留「`filter_grid` 无排序 Top-N」）。

        - `metric`：指标名 = `CostBenefitRow` 的数值字段 / 属性（与 `pareto / score / filter_grid` 的 `_row_metric`
          同一口径：`peak_some` / `backpressure_compress_ms` / `backpressure_steps` / `swapped_kb` /
          `total_reclaimed_kb` / `kills` 等收益 / 代价指标与行上的轴快照字段）；未知指标报
          `未知的 CostBenefitRow 指标 '...'`，字符串字段（如 `zram_compress_order`）报
          `指标 'zram_compress_order' 不是数值: 'adj'`；
        - `n`：取前几名，必须是 `>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于行数时
          返回全部行的全排序（不报错）；
        - `maximize`：默认 `False` 越小越好（与 `best(minimize=True)` / `pareto` / `score` 同一默认方向），
          `True` 越大越好（如按 `total_reclaimed_kb` 取收益最大的前 N 行）；非 bool 报 `maximize 必须是 bool，得到 ...`；
        - 取值口径：某行为 `None` 报 `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与
          `whatif_query` 逐字一致）；`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`；未知指标 / 非数值按 `_row_metric`；
        - 稳定排序：取值并列时保持原报告顺序；返回**新的** `CostBenefitReport`：`rows` 按**排名顺序**（最优在前）复用
          原不可变行对象、`grid` = 子网格（`points` 与保留行 1:1 逐 id 复用、`axis_names` 保留、`axis_values` 收窄）、
          `REPORT_FIELD_AXES` 里的轴元组属性按保留行收窄（未扫描的轴仍为 `()`），其余属性不变；原报告不被修改；
        - 常与 `filter_grid` 连用（先布尔过滤再排序取头部）；子报告上 `find / pareto / score /
          rows_by_threshold / rows_by_zram_limit / grid.* / filter_grid / top_grid` 照常可用。实现委托
          `whatif_query.top_points`。
        7.65：`metric` 还可传排序键表达式节点（`memcg_global_filter` 的十类节点：`MetricBinary` / `MetricCall` / `MetricNeg` 与七类聚合节点，
        可任意嵌套，如 `avg_by("backpressure.some_threshold", "peak_some")`、`quantile_by("backpressure.some_threshold", "peak_some", 90)`、
        `avg_by("backpressure.some_threshold", "peak_some") - "peak_some"`）；表达式键在**整份报告的候选点集**（全部 `(行, 点)` 对）上求值：
        行指标经 `lambda pair, name: _row_metric(pair[0], name)`、分组轴读 `point.params[轴名]`（`axis_getter=lambda pair, axis: point_axis(pair[1], axis)`）；
        折成指标名的节点与直接传指标名同序、折成常量的节点每行同值稳定保序；表达式键报错主语是归一后的指标名或表达式描述。
        """
        ranked = top_points(
            list(zip(self.rows, self.grid.points)),
            metric,
            n,
            maximize=maximize,
            metric_value=lambda pair, name: _row_metric(pair[0], name),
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
        return replace(self, grid=grid_sub, rows=kept_rows, **updates)


    # ---------- 7.46：多指标字典序 Top-N 与按轴分组每组 Top-N（top_grid 的排序侧增强） ----------
    def top_grid_multi(
        self, metrics: Any, n: int, *, maximize: Any = ()
    ) -> "CostBenefitReport":
        """按多个行级数值指标做字典序排序取前 N 名的子报告（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 单指标无多指标字典序」）。

        - `metrics`：非空指标名序列（字典序：先比第 1 个，相等再比下一个），每个名字口径同 `top_grid`（`_row_metric`
          的 `CostBenefitRow` 数值字段 / 属性如 `peak_some` / `backpressure_steps` / `backpressure_compress_ms` /
          `compress_ms` / `some_threshold`，未知指标报 `未知的 CostBenefitRow 指标 '...'`、非数值报
          `指标 '...' 不是数值: ...`）；传单个字符串报 `metrics 必须是指标名序列（如 [...]），不能只传一个字符串 '...'`；
          空序列报 `metrics 不能为空`；某项不是非空字符串报 `metrics 里的每个指标名必须是非空字符串，得到 ...`；
          重复指标报 `metrics 不能有重复指标 '...'`；
        - `maximize`：指标名序列或单个指标名（默认 `()` = 全部越小越好；与 `pareto` / `score` 同一约定），列在其中的
          指标越大越好；非序列 / 含 bool 等报 `maximize 必须是指标名序列或单个指标名，得到 ...`，某项不是非空字符串
          报 `maximize 里的每个指标名必须是非空字符串，得到 ...`，含不在 `metrics` 里的指标报
          `maximize 含有不在 metrics 中的指标: '...'`；
        - `n`：`>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于行数时返回全部行的全排序；
        - 校验顺序：`metrics` → `maximize` → `n` → 无行 `points 不能为空` → 逐个指标取值校验；并列稳定：整个指标向量
          完全并列时保持原报告顺序；单指标、`maximize=()` 时与 `top_grid(metric, n, maximize=False)` 同序；
        - 返回**新的** `CostBenefitReport`：`rows` 与 `grid.points` 按**排名顺序** 1:1 逐 id 复用、`grid.axis_values` 与
          `REPORT_FIELD_AXES` 轴元组属性按保留行收窄（未扫描的轴仍为 `()`）、其余属性不变；原报告不被修改。实现委托
          `whatif_query.top_points_multi`（见 knowledge/04 4.31 节）。
        7.65：`metrics` 每项还可为排序键表达式节点（与 `top_grid` 同一节点口径，整列在整份报告的 `(行, 点)` 上求值、分组轴读点参数），
        `maximize` 每项同理且可直接传单个节点（如 `maximize=[avg_by("backpressure.some_threshold", "peak_some")]`）；节点先归一，
        折成指标名 / 常量的节点与同值字符串 / 常量同口径去重（`[peak_some + 0, "peak_some"]` 报重复）。
        """
        ranked = top_points_multi(
            list(zip(self.rows, self.grid.points)),
            metrics,
            n,
            maximize=maximize,
            metric_value=lambda pair, name: _row_metric(pair[0], name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return self._subreport([(row, point) for (row, point), _values in ranked])

    def top_grid_by(
        self, group_by: Sequence[str], metric: Any, n: int, *, maximize: bool = False
    ) -> "CostBenefitReport":
        """按网格轴分组、每组内按单个行级指标取前 N 名的子报告（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 无分组 Top-N」）。

        - `group_by`：非空轴名序列（可一个轴如 `["backpressure.some_threshold"]`，或多个轴；轴写法同 `lmkd_whatif`，
          经 `canonical_axis_name` 归一）；规则同 `pivot_n`：传单个字符串 / bytes / 映射 / 非可迭代报
          `group_by 必须是轴名序列（如 [...]），不能只传一个字符串 '...'` / `group_by 必须是轴名序列，得到 ...`，空序列
          `group_by 不能为空`，每个轴名必须是非空字符串（否则 `group_by 里的每个轴名必须是非空字符串，得到 ...`），未知轴
          `未知轴 '...'（本网格的轴: ...）` / `无法识别的轴名 ...`，归一后重复 `group_by 需要 N 个不同的轴（'...' 重复）`；
        - `metric` / `maximize` / `n` 口径同 `top_grid`（单指标、默认越小越好、`maximize` 必须是 bool、`n >= 1` 的 int）；
          校验顺序：`metric` → `maximize` → `n` → `group_by` → `points` 不能为空；
        - 分组与顺序：分组键 = 行所在网格点在 `group_by` 各轴上的取值元组；各组按 `group_by` 轴顺序对 `axis_values` 做
          笛卡尔展开（第 1 个轴最外层）依次输出、没有点的组跳过；组内按 `_row_metric` 稳定排序取前 `min(n, 组内行数)` 名；
        - 返回**新的** `CostBenefitReport`：`rows` 与 `grid.points` 按上述顺序 1:1 逐 id 复用、`grid.axis_values` 与
          `REPORT_FIELD_AXES` 轴元组属性按保留行收窄、其余属性不变；原报告不被修改。实现委托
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
            metric_value=lambda point, name: _row_metric(
                row_by_point_id[id(point)], name
            ),
        )
        return self._subreport(
            [(row_by_point_id[id(point)], point) for point, _value in ranked]
        )

    def _subreport(
        self, kept_pairs: Sequence[Tuple[CostBenefitRow, WhatIfPoint]]
    ) -> "CostBenefitReport":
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
        return replace(self, grid=grid_sub, rows=kept_rows, **updates)


def _swap_in_base(base: SimConfig, field: str) -> Any:
    """本点未扫的 `swap_in.*` 轴取值：取 `base.swap_in` 的字段值，`base.swap_in is None` 时取 `SwapInConfig()` 默认值。"""
    cfg = base.swap_in if base.swap_in is not None else SwapInConfig()
    return getattr(cfg, field)


def _swap_in_heat_base(base: SimConfig, field: str) -> Any:
    """本点未扫的 `swap_in_heat.*` 轴取值：取 `base.swap_in_heat` 的字段值，None 时取 `SwapInHeatConfig()` 默认值。"""
    cfg = base.swap_in_heat if base.swap_in_heat is not None else SwapInHeatConfig()
    return getattr(cfg, field)


def _zram_compress_base(base: SimConfig, field: str) -> Any:
    """本点未扫的 `zram_compress.*` 轴取值：取 `base.zram_compress` 的字段值，None 时取 `ZramCompressConfig()` 默认值。"""
    cfg = base.zram_compress if base.zram_compress is not None else ZramCompressConfig()
    return getattr(cfg, field)


def _row_from_point(point: WhatIfPoint, base: SimConfig) -> CostBenefitRow:
    summary: Dict[str, Any] = point.summary
    params: Dict[str, Any] = point.params
    if base.psi_backpressure is None:
        raise ValueError(
            "代价-收益扫描需要 base 配置已设置 psi_backpressure（PsiBackpressureConfig）"
        )
    return CostBenefitRow(
        some_threshold=params[SOME_THRESHOLD_AXIS],
        swap_cost_some_per_mb=params[SWAP_COST_AXIS],
        peak_some=summary["psi_peak_some_avg10"],
        swapped_kb=summary["swapped_kb"],
        backpressure_swapped_kb=summary["backpressure_swapped_kb"],
        reclaimed_file_kb=summary["reclaimed_file_kb"],
        compress_ms=summary["swap_compress_ms"],
        backpressure_compress_ms=summary["backpressure_compress_ms"],
        kills=summary["kills"],
        backpressure_steps=summary["backpressure_steps"],
        target_margin_kb=params.get(
            TARGET_MARGIN_AXIS, base.psi_backpressure.target_margin_kb
        ),
        zram_limit_kb=params.get(ZRAM_LIMIT_AXIS, base.zram_limit_kb),
        compress_ratio=params.get(COMPRESS_RATIO_AXIS, base.compress_ratio),
        zram_peak_kb=summary["zram_peak_kb"],
        zram_used_kb=summary["zram_used_kb"],
        swap_in_kb=summary["swap_in_kb"],
        swap_in_pages=summary["swap_in_pages"],
        swap_in_ms=summary["swap_in_ms"],
        swap_in_cost_some=summary["swap_in_cost_some"],
        swap_in_steps=summary["swap_in_steps"],
        swap_in_page_kb=params.get(
            SWAP_IN_PAGE_AXIS, _swap_in_base(base, "page_kb")
        ),
        swap_in_fault_kb_per_step=params.get(
            SWAP_IN_FAULT_AXIS, _swap_in_base(base, "fault_kb_per_step")
        ),
        swap_in_decompress_ms_per_mb=params.get(
            SWAP_IN_DECOMPRESS_AXIS, _swap_in_base(base, "decompress_ms_per_mb")
        ),
        swap_in_cost_some_per_mb=params.get(
            SWAP_IN_COST_SOME_AXIS, _swap_in_base(base, "cost_some_per_mb")
        ),
        swap_in_heat_peak=summary["swap_in_heat_peak"],
        swap_in_heat_decay=params.get(
            SWAP_IN_HEAT_DECAY_AXIS, _swap_in_heat_base(base, "decay")
        ),
        swap_in_heat_fault_rate=params.get(
            SWAP_IN_HEAT_FAULT_RATE_AXIS, _swap_in_heat_base(base, "fault_rate")
        ),
        zram_compress_ms=summary["zram_compress_ms"],
        zram_decompress_ms=summary["zram_decompress_ms"],
        zram_compress_order=params.get(
            ZRAM_COMPRESS_ORDER_AXIS, _zram_compress_base(base, "order")
        ),
        zram_compress_compress_ms_per_mb=params.get(
            ZRAM_COMPRESS_COMPRESS_AXIS, _zram_compress_base(base, "compress_ms_per_mb")
        ),
        zram_compress_incompressible_ms_per_mb=params.get(
            ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS,
            _zram_compress_base(base, "incompressible_ms_per_mb"),
        ),
        zram_compress_decompress_ms_per_mb=params.get(
            ZRAM_COMPRESS_DECOMPRESS_AXIS,
            _zram_compress_base(base, "decompress_ms_per_mb"),
        ),
        zram_compress_copy_ms_per_mb=params.get(
            ZRAM_COMPRESS_COPY_AXIS, _zram_compress_base(base, "copy_ms_per_mb")
        ),
        zram_compress_cost_some=summary["zram_compress_cost_some"],
        zram_compress_some_per_compress_ms=params.get(
            ZRAM_COMPRESS_SOME_AXIS,
            _zram_compress_base(base, "some_per_compress_ms"),
        ),
    )


def run_cost_benefit_scan(
    base: SimConfig,
    processes_factory: Callable[[], Iterable[SimProcess]],
    steps: Iterable[
        Tuple[int, int] | Tuple[int, int, Iterable[Tuple[int, int]]]
    ],
    *,
    some_thresholds: Sequence[float] = DEFAULT_SOME_THRESHOLDS,
    swap_cost_some_per_mb: Sequence[float] = DEFAULT_SWAP_COST_SOME_PER_MB,
    target_margin_kb: Optional[Sequence[int]] = None,
    zram_limit_kb: Optional[Sequence[int]] = None,
    compress_ratio: Optional[Sequence[float]] = None,
    swap_in_page_kb: Optional[Sequence[int]] = None,
    swap_in_fault_kb_per_step: Optional[Sequence[int]] = None,
    swap_in_decompress_ms_per_mb: Optional[Sequence[float]] = None,
    swap_in_cost_some_per_mb: Optional[Sequence[float]] = None,
    swap_in_heat_decay: Optional[Sequence[float]] = None,
    swap_in_heat_fault_rate: Optional[Sequence[float]] = None,
    zram_compress_order: Optional[Sequence[str]] = None,
    zram_compress_compress_ms_per_mb: Optional[Sequence[float]] = None,
    zram_compress_incompressible_ms_per_mb: Optional[Sequence[float]] = None,
    zram_compress_decompress_ms_per_mb: Optional[Sequence[float]] = None,
    zram_compress_copy_ms_per_mb: Optional[Sequence[float]] = None,
    zram_compress_some_per_compress_ms: Optional[Sequence[float]] = None,
    free_kb: Optional[int] = None,
    max_points: int = 256,
) -> CostBenefitReport:
    """代价-收益联合扫描预设：`backpressure.some_threshold` × `swap_cost.swap_cost_some_per_mb`（+ 可选十五轴）。

    - 要求 `base.psi_backpressure` 与 `base.swap_cost` 均已设置（反压阈值 + 换出代价模型），否则 `ValueError`；
    - 取值序列都不能为空（`ValueError("some_thresholds 不能为空" / "swap_cost_some_per_mb 不能为空" /
      "<可选轴参数名> 不能为空")`）；
    - `target_margin_kb` / `zram_limit_kb` / `compress_ratio` 默认 `None` = 不扫该轴（该轴取 `base` 的配置值，
      网格仍是原来两轴，行字段记录 `base` 值）；传入序列后按 `backpressure.target_margin_kb` →
      `sim.zram_limit_kb` → `sim.compress_ratio` 的顺序追加为内层轴（前两轴始终在外层）；
    - 4 个换入轴 `swap_in_page_kb` / `swap_in_fault_kb_per_step` / `swap_in_decompress_ms_per_mb` /
      `swap_in_cost_some_per_mb` 同样默认 `None` = 不扫（行字段取 `base.swap_in` 的值，`base.swap_in is None`
      时取 `SwapInConfig()` 默认值）；传入后接在 `sim.compress_ratio` 之后按上述顺序追加为更内层轴
      （轴名 `swap_in.page_kb` / `swap_in.fault_kb_per_step` / `swap_in.decompress_ms_per_mb` /
      `swap_in.cost_some_per_mb`）；任一换入轴传入时要求 `base.swap_in` 非 None，否则 `run_grid` 抛
      `swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）`；
    - 2 个热度换入轴 `swap_in_heat_decay` / `swap_in_heat_fault_rate`（7.18 节）默认 `None` = 不扫（行字段取
      `base.swap_in_heat` 的值，`base.swap_in_heat is None` 时取 `SwapInHeatConfig()` 默认值 0.5 / 0.5）；
      传入后接在 `swap_in.cost_some_per_mb` 之后按上述顺序追加为最内层轴（轴名 `swap_in_heat.decay` /
      `swap_in_heat.fault_rate`）；任一热度轴传入时要求 `base.swap_in_heat` 非 None，否则 `run_grid` 抛
      `swap_in_heat.* 轴需要 base 配置已设置 swap_in_heat（SwapInHeatConfig）`；`steps` 支持三元组
      `(ts_ms, alloc_kb, accesses)`（热度模式需带访问事件才能换入，见 7.18 节）；
    - 5 个 zram 非线性压缩轴 `zram_compress_order` / `zram_compress_compress_ms_per_mb` /
      `zram_compress_incompressible_ms_per_mb` / `zram_compress_decompress_ms_per_mb` /
      `zram_compress_copy_ms_per_mb`（7.20 节）默认 `None` = 不扫（行字段取 `base.zram_compress` 的值，
      `base.zram_compress is None` 时取 `ZramCompressConfig()` 默认值 `"adj"` / 0.0 / 0.0 / 0.0 / 0.0）；
      传入后接在 `swap_in_heat.fault_rate` 之后按上述顺序追加为更内层轴（轴名 `zram_compress.order` /
      `zram_compress.compress_ms_per_mb` / `zram_compress.incompressible_ms_per_mb` /
      `zram_compress.decompress_ms_per_mb` / `zram_compress.copy_ms_per_mb`）；任一 zram 压缩轴传入时要求
      `base.zram_compress` 非 None，否则 `run_grid` 抛
      `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`；
    - 第 6 个 zram 压缩轴 `zram_compress_some_per_compress_ms`（7.22 节：压缩耗时反馈到 PSI some 的系数）默认
      `None` = 不扫（行字段快照取 `base.zram_compress.some_per_compress_ms`，`base.zram_compress is None` 时取
      `ZramCompressConfig()` 默认值 0.0）；传入后接在 `zram_compress.copy_ms_per_mb` 之后作为最内层轴
      （轴名 `zram_compress.some_per_compress_ms`）；要求 `base.zram_compress` 非 None（同上前提），
      且扫出的取值 > 0 时还要求 `base.psi` 非 None，否则该组合被包成
      `参数组合 {...} 非法: zram_compress.some_per_compress_ms > 0 需要同时启用 psi（...）`；
    - 其余校验（`max_points`、字段非法取值包装成 `参数组合 {...} 非法:`）复用 `lmkd_whatif.run_grid`。
    """
    if base.psi_backpressure is None:
        raise ValueError(
            "代价-收益扫描需要 base 配置已设置 psi_backpressure（PsiBackpressureConfig）"
        )
    if base.swap_cost is None:
        raise ValueError("代价-收益扫描需要 base 配置已设置 swap_cost（SwapCostConfig）")
    thresholds = tuple(some_thresholds)
    costs = tuple(swap_cost_some_per_mb)
    if not thresholds:
        raise ValueError("some_thresholds 不能为空")
    if not costs:
        raise ValueError("swap_cost_some_per_mb 不能为空")
    margins: Tuple[int, ...] = ()
    if target_margin_kb is not None:
        margins = tuple(target_margin_kb)
        if not margins:
            raise ValueError("target_margin_kb 不能为空")
    zrams: Tuple[int, ...] = ()
    if zram_limit_kb is not None:
        zrams = tuple(zram_limit_kb)
        if not zrams:
            raise ValueError("zram_limit_kb 不能为空")
    ratios: Tuple[float, ...] = ()
    if compress_ratio is not None:
        ratios = tuple(compress_ratio)
        if not ratios:
            raise ValueError("compress_ratio 不能为空")
    in_pages: Tuple[int, ...] = ()
    if swap_in_page_kb is not None:
        in_pages = tuple(swap_in_page_kb)
        if not in_pages:
            raise ValueError("swap_in_page_kb 不能为空")
    in_faults: Tuple[int, ...] = ()
    if swap_in_fault_kb_per_step is not None:
        in_faults = tuple(swap_in_fault_kb_per_step)
        if not in_faults:
            raise ValueError("swap_in_fault_kb_per_step 不能为空")
    in_decompress: Tuple[float, ...] = ()
    if swap_in_decompress_ms_per_mb is not None:
        in_decompress = tuple(swap_in_decompress_ms_per_mb)
        if not in_decompress:
            raise ValueError("swap_in_decompress_ms_per_mb 不能为空")
    in_cost_some: Tuple[float, ...] = ()
    if swap_in_cost_some_per_mb is not None:
        in_cost_some = tuple(swap_in_cost_some_per_mb)
        if not in_cost_some:
            raise ValueError("swap_in_cost_some_per_mb 不能为空")
    heat_decays: Tuple[float, ...] = ()
    if swap_in_heat_decay is not None:
        heat_decays = tuple(swap_in_heat_decay)
        if not heat_decays:
            raise ValueError("swap_in_heat_decay 不能为空")
    heat_rates: Tuple[float, ...] = ()
    if swap_in_heat_fault_rate is not None:
        heat_rates = tuple(swap_in_heat_fault_rate)
        if not heat_rates:
            raise ValueError("swap_in_heat_fault_rate 不能为空")
    zc_orders: Tuple[str, ...] = ()
    if zram_compress_order is not None:
        zc_orders = tuple(zram_compress_order)
        if not zc_orders:
            raise ValueError("zram_compress_order 不能为空")
    zc_compress: Tuple[float, ...] = ()
    if zram_compress_compress_ms_per_mb is not None:
        zc_compress = tuple(zram_compress_compress_ms_per_mb)
        if not zc_compress:
            raise ValueError("zram_compress_compress_ms_per_mb 不能为空")
    zc_incompressible: Tuple[float, ...] = ()
    if zram_compress_incompressible_ms_per_mb is not None:
        zc_incompressible = tuple(zram_compress_incompressible_ms_per_mb)
        if not zc_incompressible:
            raise ValueError("zram_compress_incompressible_ms_per_mb 不能为空")
    zc_decompress: Tuple[float, ...] = ()
    if zram_compress_decompress_ms_per_mb is not None:
        zc_decompress = tuple(zram_compress_decompress_ms_per_mb)
        if not zc_decompress:
            raise ValueError("zram_compress_decompress_ms_per_mb 不能为空")
    zc_copy: Tuple[float, ...] = ()
    if zram_compress_copy_ms_per_mb is not None:
        zc_copy = tuple(zram_compress_copy_ms_per_mb)
        if not zc_copy:
            raise ValueError("zram_compress_copy_ms_per_mb 不能为空")
    zc_some: Tuple[float, ...] = ()
    if zram_compress_some_per_compress_ms is not None:
        zc_some = tuple(zram_compress_some_per_compress_ms)
        if not zc_some:
            raise ValueError("zram_compress_some_per_compress_ms 不能为空")
    axes: Dict[str, Sequence[Any]] = {
        SOME_THRESHOLD_AXIS: thresholds,
        SWAP_COST_AXIS: costs,
    }
    if margins:
        axes[TARGET_MARGIN_AXIS] = margins
    if zrams:
        axes[ZRAM_LIMIT_AXIS] = zrams
    if ratios:
        axes[COMPRESS_RATIO_AXIS] = ratios
    if in_pages:
        axes[SWAP_IN_PAGE_AXIS] = in_pages
    if in_faults:
        axes[SWAP_IN_FAULT_AXIS] = in_faults
    if in_decompress:
        axes[SWAP_IN_DECOMPRESS_AXIS] = in_decompress
    if in_cost_some:
        axes[SWAP_IN_COST_SOME_AXIS] = in_cost_some
    if heat_decays:
        axes[SWAP_IN_HEAT_DECAY_AXIS] = heat_decays
    if heat_rates:
        axes[SWAP_IN_HEAT_FAULT_RATE_AXIS] = heat_rates
    if zc_orders:
        axes[ZRAM_COMPRESS_ORDER_AXIS] = zc_orders
    if zc_compress:
        axes[ZRAM_COMPRESS_COMPRESS_AXIS] = zc_compress
    if zc_incompressible:
        axes[ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS] = zc_incompressible
    if zc_decompress:
        axes[ZRAM_COMPRESS_DECOMPRESS_AXIS] = zc_decompress
    if zc_copy:
        axes[ZRAM_COMPRESS_COPY_AXIS] = zc_copy
    if zc_some:
        axes[ZRAM_COMPRESS_SOME_AXIS] = zc_some
    grid = run_grid(
        base,
        processes_factory,
        steps,
        axes,
        free_kb=free_kb,
        max_points=max_points,
    )
    rows = tuple(_row_from_point(point, base) for point in grid.points)
    return CostBenefitReport(
        grid=grid,
        some_thresholds=thresholds,
        swap_cost_some_per_mb=costs,
        rows=rows,
        target_margin_kb=margins,
        zram_limit_kb=zrams,
        compress_ratio=ratios,
        swap_in_page_kb=in_pages,
        swap_in_fault_kb_per_step=in_faults,
        swap_in_decompress_ms_per_mb=in_decompress,
        swap_in_cost_some_per_mb=in_cost_some,
        swap_in_heat_decay=heat_decays,
        swap_in_heat_fault_rate=heat_rates,
        zram_compress_order=zc_orders,
        zram_compress_compress_ms_per_mb=zc_compress,
        zram_compress_incompressible_ms_per_mb=zc_incompressible,
        zram_compress_decompress_ms_per_mb=zc_decompress,
        zram_compress_copy_ms_per_mb=zc_copy,
        zram_compress_some_per_compress_ms=zc_some,
    )
