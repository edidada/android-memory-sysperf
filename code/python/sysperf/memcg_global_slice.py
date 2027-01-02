"""整机联动跨点网格的区间 / 多取值切片（7.37，闭合 7.36 遗留「subset 只支持等值切片，不支持区间 / 多取值集合」）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.22 节（4.19 的等值子网格 `subset` + 4.21 的跨点视图导出）。

`memcg_global_whatif.select_subgrid`（`MemcgGlobalWhatIfResult.subset`）只能按「轴 → 单个取值」做等值过滤：
真机调参时更常问的是「`min_adj` 取 800 或 900 的这几档」「`kill_timeout_ms` 在 0 ~ 500 之间（含端点）」「`low_kb`
大于等于 500」——等值切片只能一次选一个值，区间要自己逐档拼。本模块把「轴 → 切片条件」推广成 4 种写法，
全部纯函数、只读、不碰模拟器：

- **标量等值**（与 `subset` 完全同语义）：`{"link.lmkd.min_adj": 850}`；
- **多取值集合**（`list / tuple / set / frozenset`，元素间 OR，逐个校验都在该轴取值序列里，允许重复）：
  `{"link.lmkd.min_adj": [800, 900]}`、`{"link.lmkd.kill_timeout_ms": (0, 500)}`；
- **`range`**（Python 半开区间 `[start, stop)`，可带步长 / 负步长，只匹配数值轴取值）：
  `{"link.lmkd.min_adj": range(800, 900)}` → 800 / 850（不含 900）；`range(0, 501, 500)` → 0 / 500；
- **`AxisWindow`**（显式区间对象，`lo` / `hi` 可为 `None` 表示该端不设界，默认两端闭）：
  `AxisWindow(800, 850)`、`AxisWindow(lo=850)`、`AxisWindow(lo=800, hi=850, hi_inclusive=False)`。

口径（与 4.19 的 `select_subgrid` / `subset` 对齐）：

- 轴名写法同 `parse_global_axis`：`MemcgGlobalWhatIfResult.slice_grid` 走 `canonical_global_axis_name` 归一，
  纯函数 `slice_points` 通过可选的 `canonicalize` 回调归一（不传就按调用方给的规范轴名匹配，不 import whatif 避免循环依赖）；
- 多轴条件是 AND（每个轴各自匹配即可），单轴的集合 / range / 区间内部是 OR；
- 返回 `(kept_points, narrowed_axis_values)`：`kept_points` 保持 `points` 原顺序、复用不可变点对象；
  `narrowed_axis_values` 保留 `axis_names` 的全部轴（不删轴），每个轴的取值元组收窄为「该轴在 `kept_points` 里实际
  出现过的取值」，仍按原 `axis_values` 顺序（不是按条件里给的顺序，如 `[900, 800]` 收窄成 `(800, 900)`）；
- 校验（都是 `ValueError`，信息里带原始轴名 / 条件）：
  - 条件不是映射：`切片条件必须是 轴名 → 取值 映射`；没有任何轴条件：`slice_grid 至少需要一个轴条件`；
  - 轴名无法解析（`parse_global_axis` / `canonical_axis_name` 的报错原样抛出）或不属于本网格：
    `未知轴 '...'（本网格的轴: ...）`；
  - 标量取值不在该轴取值序列里：`轴 '...' 的取值 ... 不在本网格里（可选: [...]）`；
  - 多取值集合为空：`轴 '...' 的多取值切片不能为空`；集合里有取值不在序列里 → 同上「取值 ... 不在本网格里」；
  - `range` / `AxisWindow` 没有匹配到该轴的任何取值（例如数值区间落在空档、或对 bool / 字符串轴用区间）：
    `轴 '...' 的 range 切片 ... 没有匹配任何取值（可选: [...]）` /
    `轴 '...' 的区间切片 AxisWindow(...) 没有匹配任何取值（可选: [...]）`；
  - 不支持的切片条件（`dict` 等映射）：`轴 '...' 的切片条件 ... 不支持（支持标量等值、list/tuple/set/frozenset 多取值、range 或 AxisWindow 区间）`；
  - 规则都过但过滤后没有任何点（只有手工构造的非笛卡尔点集才会触发；完整网格 / 切片出来的子网格都是笛卡尔积）：
    `按条件 {...} 过滤后没有任何点`（与 `select_subgrid` 同文案）；
- `AxisWindow` 自身的校验（构造时立即抛 `ValueError`）：
  - `lo_inclusive` / `hi_inclusive` 必须是 bool：`AxisWindow 的 lo_inclusive / hi_inclusive 必须是 bool`；
  - `lo` 与 `hi` 不能都是 `None`：`AxisWindow 至少要给 lo 或 hi 之一`；
  - 边界必须是数值（`int / float`，`bool` 不算）或 `None`：`AxisWindow 的 lo 必须是数值或 None，得到 ...`；
  - 两端都给了时 `lo <= hi`：`AxisWindow 区间非法：lo=900 大于 hi=800`（NaN 也走这条：`not (nan <= hi)`）；
  - `lo == hi` 但至少一端开区间（区间为空）：`AxisWindow 区间为空：lo == hi（800）但至少一端为开区间`；
  - `AxisWindow.contains(value)`：只对非 bool 数值取值判断（`bool / str / None → False`），闭端 `<=` / `>=`、开端 `<` / `>`；
  - `AxisWindow.matches(values)`：按 `values` 顺序筛出 `contains` 为真的取值元组；
- `spec_matches(spec, value)`：单值谓词（标量 `==`、多取值成员、`range` 成员、`AxisWindow.contains`；`range` 与
  `AxisWindow` 都只匹配非 bool 数值，`dict` 等不支持的条件抛 `ValueError`）——代价-收益报告过滤行时复用同一份口径；
- 约定：只读（不改点 / 原结果对象；每次返回新元组 / 新字典）；`MemcgGlobalWhatIfResult.slice_grid(criteria=None, **kwargs)`
  与 `MemcgGlobalCostBenefitReport.slice_grid(criteria=None, **kwargs)` 在各自模块里一行委托本模块（报告侧按 11 个行字段
  映射到底层网格轴名）；子网格上 `find / values / marginal / pivot / pivot_n / pareto / score / rows / kills_by_pid /
  kill_timeline / kill_attribution / blocked_reasons / blocked_reason_attribution / export / subset / slice_grid`
  全部照常可用。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .whatif_query import format_params

# 不支持的切片条件（dict 等映射）的统一说明
_SUPPORTED_SPECS = "支持标量等值、list/tuple/set/frozenset 多取值、range 或 AxisWindow 区间"
_EMPTY_CRITERIA_MESSAGE = "slice_grid 至少需要一个轴条件"
_MAPPING_CRITERIA_MESSAGE = "切片条件必须是 轴名 → 取值 映射"


@dataclass(frozen=True)
class AxisWindow:
    """轴取值区间切片（7.37）：默认两端闭，`lo=None` / `hi=None` 表示该端不设界；边界只接受非 bool 数值。

    - `AxisWindow(800, 900)`：`800 <= v <= 900`；
    - `AxisWindow(lo=850)`：`v >= 850`（上界不设）；`AxisWindow(hi=800)`：`v <= 800`；
    - `AxisWindow(lo=800, hi=850, hi_inclusive=False)`：`800 <= v < 850`；
    - 非法构造（两端都 None / 边界非数值或 bool / `lo > hi` / `lo == hi` 但至少一端开区间）在 `__post_init__`
      立即抛 `ValueError`。
    """

    lo: Optional[float] = None
    hi: Optional[float] = None
    lo_inclusive: bool = True
    hi_inclusive: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.lo_inclusive, bool) or not isinstance(self.hi_inclusive, bool):
            raise ValueError("AxisWindow 的 lo_inclusive / hi_inclusive 必须是 bool")
        if self.lo is None and self.hi is None:
            raise ValueError("AxisWindow 至少要给 lo 或 hi 之一")
        for name, bound in (("lo", self.lo), ("hi", self.hi)):
            if bound is None:
                continue
            if isinstance(bound, bool) or not isinstance(bound, (int, float)):
                raise ValueError(
                    f"AxisWindow 的 {name} 必须是数值或 None，得到 {bound!r}"
                )
        if self.lo is not None and self.hi is not None:
            if not (self.lo <= self.hi):
                raise ValueError(
                    f"AxisWindow 区间非法：lo={self.lo!r} 大于 hi={self.hi!r}"
                )
            if self.lo == self.hi and not (self.lo_inclusive and self.hi_inclusive):
                raise ValueError(
                    f"AxisWindow 区间为空：lo == hi（{self.lo!r}）但至少一端为开区间"
                )

    def contains(self, value: Any) -> bool:
        """取值是否落在区间内：只判断非 bool 数值（`bool / str / None` 一律 `False`）。"""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if self.lo is not None:
            if value < self.lo or (value == self.lo and not self.lo_inclusive):
                return False
        if self.hi is not None:
            if value > self.hi or (value == self.hi and not self.hi_inclusive):
                return False
        return True

    def matches(self, values: Iterable[Any]) -> Tuple[Any, ...]:
        """按 `values` 原顺序筛出落在区间内的取值元组（不改入参）。"""
        return tuple(v for v in values if self.contains(v))


def _range_contains(spec: range, value: Any) -> bool:
    """`value` 是否属于 `range`：只匹配非 bool 数值（与 `AxisWindow.contains` 同口径）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return value in spec


def spec_matches(spec: Any, value: Any) -> bool:
    """判断单个取值 `value` 是否满足切片条件 `spec`（7.37；代价-收益报告过滤行时复用）。

    - `AxisWindow` → `spec.contains(value)`；`range` → 非 bool 数值的 `value in spec`；
    - `list / tuple / set / frozenset` → 成员判断（`value in spec`）；
    - `dict` 等映射 → `ValueError("切片条件 ... 不支持（支持标量等值、list/tuple/set/frozenset 多取值、range 或 AxisWindow 区间）")`；
    - 其余标量 → `value == spec`。
    """
    if isinstance(spec, AxisWindow):
        return spec.contains(value)
    if isinstance(spec, range):
        return _range_contains(spec, value)
    if isinstance(spec, (list, tuple, set, frozenset)):
        return value in spec
    if isinstance(spec, Mapping):
        raise ValueError(f"切片条件 {spec!r} 不支持（{_SUPPORTED_SPECS}）")
    return value == spec


def _validate_spec(axis_label: str, allowed: Tuple[Any, ...], spec: Any) -> None:
    """校验一条轴切片条件能否作用在该轴的取值序列 `allowed` 上；不合法抛 `ValueError`。"""
    choices = list(allowed)
    if isinstance(spec, AxisWindow):
        if not any(spec.contains(v) for v in allowed):
            raise ValueError(
                f"{axis_label} 的区间切片 {spec!r} 没有匹配任何取值（可选: {choices!r}）"
            )
        return
    if isinstance(spec, range):
        if not any(_range_contains(spec, v) for v in allowed):
            raise ValueError(
                f"{axis_label} 的 range 切片 {spec!r} 没有匹配任何取值（可选: {choices!r}）"
            )
        return
    if isinstance(spec, (list, tuple, set, frozenset)):
        items: List[Any] = list(spec)
        if not items:
            raise ValueError(f"{axis_label} 的多取值切片不能为空")
        for item in items:
            if item not in allowed:
                raise ValueError(
                    f"{axis_label} 的取值 {item!r} 不在本网格里（可选: {choices!r}）"
                )
        return
    if isinstance(spec, Mapping):
        raise ValueError(f"{axis_label} 的切片条件 {spec!r} 不支持（{_SUPPORTED_SPECS}）")
    if spec not in allowed:
        raise ValueError(
            f"{axis_label} 的取值 {spec!r} 不在本网格里（可选: {choices!r}）"
        )


def slice_points(
    points: Sequence[Any],
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    criteria: Mapping[str, Any],
    *,
    canonicalize: Optional[Callable[[str], str]] = None,
) -> Tuple[Tuple[Any, ...], Dict[str, Tuple[Any, ...]]]:
    """按「轴 → 切片条件」过滤网格点并收窄轴取值（7.37；`slice_grid()` 的实现）。

    - `points`：网格点序列（每个点至少有 `.params`）；`axis_names`：规范轴名有序序列（只读，不删轴）；
      `axis_values`：轴 → 该轴完整取值元组（有序）；`criteria`：`轴名 → 条件` 映射，条件见模块 docstring；
    - `canonicalize`：可选轴名归一函数（如 `memcg_global_whatif.canonical_global_axis_name`）；`None` 表示
      `criteria` 的键已是规范轴名；
    - 返回 `(kept_points, narrowed_axis_values)`：`kept_points` 保持 `points` 原顺序并复用点对象；
      `narrowed_axis_values` 保留 `axis_names` 的全部轴，每个轴的取值收窄为该轴在 `kept_points` 里实际出现过的取值
      （仍按原 `axis_values` 顺序）；
    - 所有校验失败都抛 `ValueError`（文案见模块 docstring）。
    """
    if not isinstance(criteria, Mapping):
        raise ValueError(_MAPPING_CRITERIA_MESSAGE)
    if not criteria:
        raise ValueError(_EMPTY_CRITERIA_MESSAGE)
    canon_criteria: Dict[str, Any] = {}
    for raw_name, spec in criteria.items():
        canon = canonicalize(raw_name) if canonicalize is not None else raw_name
        if canon not in axis_names:
            raise ValueError(
                f"未知轴 {raw_name!r}（本网格的轴: {', '.join(axis_names)}）"
            )
        _validate_spec(f"轴 {raw_name!r}", tuple(axis_values[canon]), spec)
        canon_criteria[canon] = spec
    kept = tuple(
        p
        for p in points
        if all(spec_matches(spec, p.params.get(name)) for name, spec in canon_criteria.items())
    )
    if not kept:
        raise ValueError(
            f"按条件 {format_params(canon_criteria)} 过滤后没有任何点"
        )
    narrowed: Dict[str, Tuple[Any, ...]] = {}
    for name in axis_names:
        present = {p.params[name] for p in kept}
        narrowed[name] = tuple(v for v in axis_values[name] if v in present)
    return kept, narrowed
