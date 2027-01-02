"""整机联动跨点视图的阻断原因 × 参数轴透视（7.38，闭合 7.37 遗留「阻断原因按参数列透视表未做」）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.23 节（4.20 阻断原因分布与归属 / 4.22 切片子网格）。

`blocked_reasons()` 汇总「每个原因合计多少步、多少点」，`blocked_reason_attribution()` 给出「每个（点 × 原因）
被挡几步」，但调参时还会问：「冷却挡杀（kill_timeout）主要落在 min_adj 的哪一档 / kill_timeout_ms 的哪一列？」
「把 min_adj 从 850 降到 800，no_victim 那一列会不会被压到 0？」——即把归属明细按「原因（行）× 参数轴取值
（列）」做一张透视表。本模块用一层只读纯函数（只 import `whatif_query.require_axis`，不 import whatif / 模拟器）
实现它，并给两层结果对象各加一个 `blocked_reason_pivot(axes)`：

- `pivot_blocked_reasons(points, axis_names, axis_values, axes, *, canonicalize, reason_counts=None)`：
  - `points`：网格点序列（只读 `point.params[轴]` 与 `reason_counts(point)`）；
  - `axes`：非空轴名序列（`["link.lmkd.min_adj"]` / `["link.lmkd.min_adj", "link.lmkd.kill_timeout_ms"]`），
    每个轴经 `canonicalize` 归一后须属于 `axis_names`，归一后不能重复；
  - `reason_counts`：回调 `点 → 原因映射`（默认取 `point.lmkd_blocked_reason_counts`）；
  - 返回 `原因 → {轴取值元组 → 阻断次数合计}`：
    - 外层原因键：只含真实出现过的原因（某点上该原因次数 > 0），按网格里**首次出现**的先后插入（遍历点序、
      每点按映射迭代序、次数 <= 0 的条目忽略）——与 `blocked_reasons()` 的外层键序一致；
    - 内层列键：按 `axes` 给定顺序做笛卡尔展开（第 1 个轴最外层），每个轴按 `axis_values` 顺序；每个原因对
      **每一列**都有一格（该列没有阻断就补 0，透视表语义；与 `blocked_reason_counts` 原字典「不补 0」区分）；
    - 单元格：该原因在该列（轴取值组合）上所有点的阻断次数合计（`int`，= Σ 点 `reason_counts` 的该原因次数）；
    - 不在 `axis_values` 展开列里的点（手工构造的收窄不一致）整点跳过：不计入任何列、也不产生原因行；
  - 没有任何阻断（空点集 / 各点都空 / 只有 <= 0 的次数）→ `{}`；
  - 不修改入参；每次调用都新建嵌套字典，改返回值不影响调用方；
- 校验（都是 `ValueError`）：
  - `axes` 是字符串或字节：`axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 'link.lmkd.min_adj'`；
  - `axes` 是映射：`axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能传映射 {...}`；
  - `axes` 为空：`blocked_reason_pivot 至少需要一个轴`；
  - 轴名无法解析 / 轴不属于本网格：`require_axis` 的 `未知轴 ...（本网格的轴: ...）`（无法解析的轴名由
    `canonicalize` 自己抛，如 `未知的 LinkLmkdConfig 轴字段: ...`）；
  - 归一后重复：`blocked_reason_pivot 需要 N 个不同的轴（'...' 重复）`；
- 方法：`MemcgGlobalWhatIfResult.blocked_reason_pivot(axes)` 委托本模块
  （`canonicalize=canonical_global_axis_name`）；`MemcgGlobalCostBenefitReport.blocked_reason_pivot(axes)` 委托
  `self.grid.blocked_reason_pivot(axes)`（行 ↔ 点 1:1，轴名用 `report.axis_names` 的规范网格轴名；子报告
  `subset / slice_grid` 的 `grid` 已是子网格，透视自动只含子网格的列与阻断）。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

import itertools
from collections.abc import Mapping as _MappingABC
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .whatif_query import require_axis

# 原因映射取值回调：点 → {原因: 次数}
ReasonCountsGetter = Callable[[Any], Mapping[str, int]]


def _default_reason_counts(point: Any) -> Mapping[str, int]:
    """默认取点上的阻断原因原字典（`MemcgGlobalWhatIfPoint.lmkd_blocked_reason_counts`）。"""
    return point.lmkd_blocked_reason_counts


def pivot_blocked_reasons(
    points: Sequence[Any],
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    axes: Sequence[str],
    *,
    canonicalize: Callable[[str], str],
    reason_counts: Optional[ReasonCountsGetter] = None,
) -> Dict[str, Dict[Tuple[Any, ...], int]]:
    """把阻断原因按参数轴取值做透视表：`原因 → {轴取值元组 → 阻断次数合计}`（7.38）。

    口径、校验与报错见模块 docstring。只读、不改入参；每次调用都新建嵌套字典。
    """
    if isinstance(axes, (str, bytes)):
        raise ValueError(
            f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 {axes!r}"
        )
    if isinstance(axes, _MappingABC):
        raise ValueError(
            f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能传映射 {axes!r}"
        )
    axis_list: List[str] = list(axes)
    if not axis_list:
        raise ValueError("blocked_reason_pivot 至少需要一个轴")
    canon_axes: List[str] = []
    for raw_axis in axis_list:
        canon = require_axis(axis_names, raw_axis, canonicalize=canonicalize)
        if canon in canon_axes:
            raise ValueError(
                f"blocked_reason_pivot 需要 {len(axis_list)} 个不同的轴（{raw_axis!r} 重复）"
            )
        canon_axes.append(canon)
    combos = list(itertools.product(*(tuple(axis_values[axis]) for axis in canon_axes)))
    col_set = set(combos)
    getter = reason_counts if reason_counts is not None else _default_reason_counts
    raw: Dict[str, Dict[Tuple[Any, ...], int]] = {}
    order: List[str] = []
    for point in points:
        key = tuple(point.params[axis] for axis in canon_axes)
        if key not in col_set:
            continue
        counts = getter(point)
        for reason, count in counts.items():
            if count <= 0:
                continue
            cells = raw.get(reason)
            if cells is None:
                cells = {}
                raw[reason] = cells
                order.append(reason)
            cells[key] = cells.get(key, 0) + count
    out: Dict[str, Dict[Tuple[Any, ...], int]] = {}
    for reason in order:
        cells = raw[reason]
        out[reason] = {combo: cells.get(combo, 0) for combo in combos}
    return out
