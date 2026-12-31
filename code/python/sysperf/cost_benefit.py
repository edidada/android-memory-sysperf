"""代价-收益联合扫描预设：`some_threshold × swap_cost_some_per_mb` 的帕累托网格。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md` 第 7.10 节。

第 7.8 节的 `lmkd_whatif.run_grid` 是通用笛卡尔积扫描；调 PSI 反压时最常问的一个具体问题是：
**「把 some_threshold 调低换来更低的 some 峰值，要付出多少换出压缩代价？把换出代价系数算进来之后，这个收益还剩多少？」**
本模块把这个问题的网格、字段提取与多指标帕累托前沿做成一个可单测、可微基准的预设：

- 轴固定为 `backpressure.some_threshold`（反压触发阈值）× `swap_cost.swap_cost_some_per_mb`（换出代价系数，
  配合 `base.swap_cost` 的 `compress_ms_per_mb` 与 `scope`）；
- `CostBenefitRow` 把每个点的 `summary()` 里代价 / 收益相关的字段展开成一行：
  收益侧 `peak_some`（some 峰值，越低越好）、`swapped_kb` / `backpressure_swapped_kb` / `reclaimed_file_kb`；
  代价侧 `compress_ms`（`swap_compress_ms` 全部换出压缩耗时）、`backpressure_compress_ms`（反压部分）、`kills`；
- `CostBenefitReport.pareto(metrics)` 求多指标帕累托前沿（所有指标统一按「越小越好」，不被任何其他点支配）；
- `report.grid` 仍是 `WhatIfResult`，可继续用 `marginal` / `pivot` 查主效应与两轴交互。

约束（`ValueError`）：`base.psi_backpressure` 与 `base.swap_cost` 必须都已设置；两个取值序列不能为空；
点数上限沿用 `lmkd_whatif.run_grid` 的 `max_points`（默认 256），非法组合以 `参数组合 {...} 非法:` 报出。
所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .lmkd_whatif import WhatIfPoint, WhatIfResult, run_grid
from .reclaim_sim import SimConfig, SimProcess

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
    "kills",
)

SOME_THRESHOLD_AXIS = "backpressure.some_threshold"
SWAP_COST_AXIS = "swap_cost.swap_cost_some_per_mb"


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

    @property
    def total_reclaimed_kb(self) -> int:
        """总回收收益：回收文件页 + 换出原始匿名页（kB）。"""
        return self.reclaimed_file_kb + self.swapped_kb


def _row_metric(row: CostBenefitRow, name: str) -> float:
    if not hasattr(row, name):
        raise ValueError(f"未知的 CostBenefitRow 指标 {name!r}")
    value = getattr(row, name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"指标 {name!r} 不是数值: {value!r}")
    return float(value)


@dataclass(frozen=True)
class CostBenefitReport:
    """`run_cost_benefit_scan` 的返回值：原始网格 + 展开后的代价-收益行。"""

    grid: WhatIfResult
    some_thresholds: Tuple[float, ...]
    swap_cost_some_per_mb: Tuple[float, ...]
    rows: Tuple[CostBenefitRow, ...]

    def __len__(self) -> int:
        return len(self.rows)

    def find(self, some_threshold: float, swap_cost_some_per_mb: float) -> CostBenefitRow:
        """按 `(some_threshold, swap_cost_some_per_mb)` 查唯一的点；找不到抛 KeyError。"""
        for row in self.rows:
            if (
                row.some_threshold == some_threshold
                and row.swap_cost_some_per_mb == swap_cost_some_per_mb
            ):
                return row
        raise KeyError(
            f"没有 some_threshold={some_threshold!r}、swap_cost_some_per_mb={swap_cost_some_per_mb!r} 的点"
        )

    def pareto(self, metrics: Sequence[str] = PARETO_METRICS) -> List[CostBenefitRow]:
        """多指标帕累托前沿（所有指标都按「越小越好」），保持网格顺序。

        - 定义：`a` 支配 `b` ⇔ `a` 在所有 `metrics` 上都 `<= b`，且至少一个严格 `<`；
        - 不被任何其他行支配的行进入前沿（并列最优全部保留语义下，指标向量完全相同的行只保留
          最先出现的那一行，避免重复）；
        - `metrics` 为空或含未知指标名 → `ValueError`。
        """
        if not metrics:
            raise ValueError("metrics 不能为空")
        vectors = [(row, tuple(_row_metric(row, m) for m in metrics)) for row in self.rows]
        front: List[CostBenefitRow] = []
        seen: List[Tuple[float, ...]] = []
        for row, vec in vectors:
            if vec in seen:
                continue
            seen.append(vec)
            dominated = any(
                all(a <= b for a, b in zip(other, vec))
                and any(a < b for a, b in zip(other, vec))
                for _, other in vectors
            )
            if not dominated:
                front.append(row)
        return front

    def rows_by_threshold(self, some_threshold: float) -> List[CostBenefitRow]:
        """取某个 `some_threshold` 下的所有行（按 `swap_cost_some_per_mb` 顺序）；无匹配抛 KeyError。"""
        matched = [r for r in self.rows if r.some_threshold == some_threshold]
        if not matched:
            raise KeyError(f"没有 some_threshold={some_threshold!r} 的点")
        return matched


def _row_from_point(point: WhatIfPoint) -> CostBenefitRow:
    summary: Dict[str, Any] = point.summary
    return CostBenefitRow(
        some_threshold=point.params[SOME_THRESHOLD_AXIS],
        swap_cost_some_per_mb=point.params[SWAP_COST_AXIS],
        peak_some=summary["psi_peak_some_avg10"],
        swapped_kb=summary["swapped_kb"],
        backpressure_swapped_kb=summary["backpressure_swapped_kb"],
        reclaimed_file_kb=summary["reclaimed_file_kb"],
        compress_ms=summary["swap_compress_ms"],
        backpressure_compress_ms=summary["backpressure_compress_ms"],
        kills=summary["kills"],
        backpressure_steps=summary["backpressure_steps"],
    )


def run_cost_benefit_scan(
    base: SimConfig,
    processes_factory: Callable[[], Iterable[SimProcess]],
    steps: Iterable[Tuple[int, int]],
    *,
    some_thresholds: Sequence[float] = DEFAULT_SOME_THRESHOLDS,
    swap_cost_some_per_mb: Sequence[float] = DEFAULT_SWAP_COST_SOME_PER_MB,
    free_kb: Optional[int] = None,
    max_points: int = 256,
) -> CostBenefitReport:
    """代价-收益联合扫描预设：`backpressure.some_threshold` × `swap_cost.swap_cost_some_per_mb`。

    - 要求 `base.psi_backpressure` 与 `base.swap_cost` 均已设置（反压阈值 + 换出代价模型），否则 `ValueError`；
    - 两个取值序列都不能为空（`ValueError("some_thresholds 不能为空" / "swap_cost_some_per_mb 不能为空")`）；
    - 其余校验（`max_points`、非法组合 `参数组合 {...} 非法:`）复用 `lmkd_whatif.run_grid`；
    - 网格顺序：`some_thresholds` 为外层轴、`swap_cost_some_per_mb` 为内层轴。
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
    grid = run_grid(
        base,
        processes_factory,
        steps,
        {
            SOME_THRESHOLD_AXIS: thresholds,
            SWAP_COST_AXIS: costs,
        },
        free_kb=free_kb,
        max_points=max_points,
    )
    rows = tuple(_row_from_point(point) for point in grid.points)
    return CostBenefitReport(
        grid=grid,
        some_thresholds=thresholds,
        swap_cost_some_per_mb=costs,
        rows=rows,
    )
