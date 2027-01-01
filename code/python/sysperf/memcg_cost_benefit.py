"""cgroup v2 限额的代价-收益预设扫描：`memory.high` × 共享 zram 上限（可选压缩代价 / 压缩比）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.4 节；`knowledge/12-end-to-end-reclaim-simulation.md` 第 8 节。

`memcg_whatif.py` 回答的是「换一个限额取值会怎样」，但真机调 `memory.high` 时只看 `free_kb` 会漏掉代价：
把后台组钉在 `high=1 000` 虽然宿主 `free` 更高、组峰值更低，代价是更多的节流步数（`throttled_steps`，分配被放慢）
和更多的 zram 换出（`swapped_kb` → 压缩 CPU 耗时 `compress_ms`、换出叠加的 some `swap_cost_some`）。
本模块在 `run_memcg_grid` 之上做一层「代价-收益预设」：

- 固定 2 个轴：`group.<组名>.high_kb`（限额，越低调得越紧）× `memcg.zram_limit_kb`（全机共享 zram 上限）；
- 可选追加 2 个代价/配置轴：`memcg.compress_ms_per_mb`（压缩代价系数，把换出量折成 CPU 毫秒）、
  `memcg.compress_ratio`（压缩比，换出同样的原始页占更少 zram、省更多宿主 `free`）；
- 每个网格点展开成一行 `MemcgCostBenefitRow`：收益侧 `group_peak_usage_kb`（组入口峰值，越低越好）/
  `free_floor_kb`（全程宿主空闲最低点，越高越好）/ `reclaimed_file_kb` / `swapped_kb` / `total_reclaimed_kb`；
  代价侧 `throttled_steps`（节流步数）/ `high_events` / `compress_ms`（换出压缩耗时 ms）/
  `swap_cost_some`（换出叠加到该组 some avg10 的增量）/ `oom_kills`（跨组 OOM kill 总数）；
  体验侧 `psi_peak_some_avg10`（该组 PSI some 峰值）/ `zram_peak_kb`；另存本点的 `compress_ms_per_mb` /
  `compress_ratio`（没扫该轴时取 `base` 配置值）；
- `MemcgCostBenefitReport` 提供 `find(high_kb, zram_limit_kb, *, compress_ms_per_mb=None, compress_ratio=None)`、
  `pareto(metrics=PARETO_METRICS, maximize=())`、`score(weights, maximize=())` 与 `grid`（底层的
  `MemcgWhatIfResult`，可继续做 `marginal / pivot / pivot_n`）；`pareto` / `score` 直接委托公共查询层
  `whatif_query.py`（与 `lmkd_whatif` / `memcg_whatif` 同一份实现，报错文案与边界一致，见 knowledge/12 7.15）。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from .memcg_whatif import MemcgWhatIfPoint, MemcgWhatIfResult, run_memcg_grid
from .whatif_query import (
    pareto as pareto_query,
    score as score_query,
)

DEFAULT_HIGH_KB: Tuple[int, ...] = (0, 1_000, 1_600)
DEFAULT_ZRAM_LIMIT_KB: Tuple[int, ...] = (0, 1_000)
DEFAULT_MAX_POINTS = 256

HIGH_KB_AXIS_TEMPLATE = "group.{group}.high_kb"
ZRAM_LIMIT_AXIS = "memcg.zram_limit_kb"
COMPRESS_MS_AXIS = "memcg.compress_ms_per_mb"
COMPRESS_RATIO_AXIS = "memcg.compress_ratio"

# 默认帕累托指标：组峰值（收益）+ 节流步数（CPU 节流代价）+ 压缩耗时（换出 CPU 代价），全部越小越好
PARETO_METRICS: Tuple[str, ...] = (
    "group_peak_usage_kb",
    "throttled_steps",
    "compress_ms",
)

# report.find 里按固定顺序补全的「可选轴」
OPTIONAL_AXES: Tuple[str, ...] = ("compress_ms_per_mb", "compress_ratio")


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

    @property
    def total_reclaimed_kb(self) -> int:
        """被扫组总共回收的内存 kB（文件页 + 换出原始匿名页）。"""
        return self.reclaimed_file_kb + self.swapped_kb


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
    ) -> MemcgCostBenefitRow:
        """按轴取值查唯一的行；未给的可选轴不参与匹配。

        - 给了不存在的取值 → `KeyError`；
        - 没给齐可选轴且匹配到多行 → `ValueError`（提示补全 `compress_ms_per_mb` / `compress_ratio`）。
        """
        wanted: Dict[str, Any] = {"high_kb": high_kb, "zram_limit_kb": zram_limit_kb}
        if compress_ms_per_mb is not None:
            wanted["compress_ms_per_mb"] = compress_ms_per_mb
        if compress_ratio is not None:
            wanted["compress_ratio"] = compress_ratio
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
        metrics: Sequence[str] = PARETO_METRICS,
        *,
        maximize: Sequence[str] = (),
    ) -> List[MemcgCostBenefitRow]:
        """多指标帕累托前沿（默认越小越好，`maximize` 里的指标越大越好），保持行顺序。

        直接委托 `whatif_query.pareto`：`a` 支配 `b` ⇔ 全部指标不差于 `b` 且至少一项严格更优，
        向量完全相同的行只留先出现的；`metrics` 为空 / `maximize` 越界 / 指标未知 → `ValueError`。
        """
        views = [_row_view(row) for row in self.rows]
        front = pareto_query(
            views, metrics, maximize=maximize, metric_value=_view_metric
        )
        return [view.row for view in front]

    def score(
        self,
        weights: Mapping[str, float],
        *,
        maximize: Sequence[str] = (),
    ) -> List[Tuple[MemcgCostBenefitRow, float]]:
        """多指标 min–max 归一化加权评分（越小越好），返回 `[(row, score)]` 按分数升序稳定排序。

        直接委托 `whatif_query.score`：`score = round(Σ weight × norm, 6)`，`max == min` → `norm = 0.0`；
        `weights` 为空 / 非数值 / 为负、`maximize` 越界、指标未知 → `ValueError`。
        """
        views = [_row_view(row) for row in self.rows]
        ranked = score_query(
            views, weights, maximize=maximize, metric_value=_view_metric
        )
        return [(view.row, score) for view, score in ranked]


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
    config: Optional[MemcgConfig] = None,
    free_kb: int = 0,
    max_points: int = DEFAULT_MAX_POINTS,
) -> MemcgCostBenefitReport:
    """扫 `group.<组名>.high_kb × memcg.zram_limit_kb`（可选追加压缩代价 / 压缩比轴），展开成代价-收益账本。

    - `group`：被扫限额的组名，必须出现在 `base_groups` 里（否则 `ValueError("未知的组: ...")`）；
    - `high_kb` / `zram_limit_kb`：两个必扫轴的取值序列（默认 `(0, 1 000, 1 600)` / `(0, 1 000)`），
      空序列 → `ValueError("<名> 不能为空")`；
    - `compress_ms_per_mb` / `compress_ratio`：可选代价 / 配置轴（`None` = 不扫，所有行取 `config` 的基准值；
      空序列 → `ValueError`）；其余校验（空轴、未知组、非法组合 `参数组合 {...} 非法: ...`、超 `max_points`）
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

    axes: Dict[str, Sequence[Any]] = {
        HIGH_KB_AXIS_TEMPLATE.format(group=group): highs,
        ZRAM_LIMIT_AXIS: zrams,
    }
    if cost_values is not None:
        axes[COMPRESS_MS_AXIS] = cost_values
    if ratio_values is not None:
        axes[COMPRESS_RATIO_AXIS] = ratio_values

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
    )
