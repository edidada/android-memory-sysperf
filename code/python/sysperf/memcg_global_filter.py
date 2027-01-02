"""整机联动跨点网格的派生指标过滤（knowledge/04 第 4.26 节，7.41）。

闭合 7.40 报告遗留 5「跨点视图的筛选只支持轴取值（`subset` / `slice_grid`），不支持对派生指标（如
`lmkd_kills >= 1`、`lmkd_blocked_steps >= 2`、`first_under_min_step == None`）直接过滤」：
调参时常见问法是「只看 LMKD 兜底真的杀了进程的点」「只看缺口 ≥ n 步的点，再看它们的阻断原因透视」——
这些条件既不是轴取值也不是行字段，而是 `values()` 口径的派生指标。

本模块是纯标准库只读层（不 import whatif / slice，避免循环依赖）：`metric_getter` 由调用方传入
（what-if 网格传 `memcg_global_whatif.metric_value`，代价-收益报告按行摘要取值），因此不绑定点 / 行类型。

- `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`：支持的 6 个比较运算符（顺序即报错提示里的可选列表）；
- `MetricWhere(metric, op, value)`（frozen dataclass）：单条谓词 `metric <op> value`，构造期校验
  指标名是非空字符串 / 运算符合法 / 阈值不是 NaN / `None` 阈值只配 `==`·`!=` / `bool` 阈值只配 `==`·`!=`；
- `normalize_where(where)`：把 `None`（无指标条件）、单个 `MetricWhere`、映射 `{"metric","op","value"}`、
  三元组 `(metric, op, value)` 或它们的任意可迭代序列统一成 `MetricWhere` 元组（幂等）；映射键必须恰好是那 3 个；
- `metric_matches(actual, cond)`：判定单个指标取值是否满足谓词——`None` 只认 `==` / `!=`（大小比较报错）、
  `bool` 只与 `bool` 比且只认 `==` / `!=`（一侧 bool 一侧非 bool 报错）、类型不可比较（如 int 与 str 比大小）
  包成 `ValueError`、`NaN` 取值按 Python 语义（`==` / 大小比较 False、`!=` True）；
- `filter_by_metrics(points, where, *, metric_getter)`：按全部条件 AND 过滤点序列，保持原顺序并复用对象，
  某条条件已失败时不再对该点求值后续条件（短路，避免无谓的取指标）；
- `narrow_axis_values(axis_names, axis_values, points)`：按保留下来的点收窄 `axis_values`（不删轴、保持原
  顺序，每个轴只留这些点实际出现过的取值）。

方法层分别挂在 `MemcgGlobalWhatIfResult.filter_grid(where=None, *, criteria=None, **kwargs)` 与
`MemcgGlobalCostBenefitReport.filter_grid(where=None, *, criteria=None, **kwargs)`（what-if 侧轴条件走
`subset()`，报告侧行条件走 `slice_grid()`）。

7.42 推广到其余四个 what-if / 代价-收益结果类（它们没有 `subset` / `slice_grid`，只按指标条件过滤）：
`memcg_whatif.MemcgWhatIfResult.filter_grid(where=None)`、`lmkd_whatif.WhatIfResult.filter_grid(where=None)`、
`cost_benefit.CostBenefitReport.filter_grid(where=None)`、`memcg_cost_benefit.MemcgCostBenefitReport.filter_grid(where=None)`；
四个方法共用 `check_filter_where(where)`（`where` 为空 → `filter_grid 至少需要一个指标条件（where）`）与
`filter_by_metrics` / `narrow_axis_values`，返回同类型的新对象（点 / 行逐 id 复用、`axis_values` 与轴元组属性收窄）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")
"""`MetricWhere.op` 支持的 6 个比较运算符（顺序即报错提示里的可选列表）。"""

_EQUALITY_OPS = ("==", "!=")
_MAPPING_KEYS = frozenset({"metric", "op", "value"})


def _unsupported_where(item: Any) -> str:
    return (
        f"指标条件 {item!r} 不支持（支持 MetricWhere(metric, op, value)、三元组 "
        "(metric, op, value) 或 {\"metric\", \"op\", \"value\"} 映射）"
    )


@dataclass(frozen=True)
class MetricWhere:
    """单条派生指标谓词（7.41）：`metric <op> value`。

    - `metric`：非空字符串（指标名是否存在于网格 / 报告由 `metric_getter` 判定）；
    - `op` ∈ `FILTER_OPS`；
    - `value`：阈值；`None` 只允许配 `==` / `!=`（配大小比较报
      `比较运算符 '>=' 需要非 None 阈值（指标 '...' 得到 None）`）；`bool` 只允许配 `==` / `!=`
      （配大小比较报 `bool 阈值 True 只支持 == / !=（指标 '...' 用了 '>='）`）；`NaN` 阈值直接拒绝
      （`指标条件 '...' 的阈值不能是 NaN`）。
    """

    metric: str
    op: str
    value: Any

    def __post_init__(self) -> None:
        if not isinstance(self.metric, str) or not self.metric:
            raise ValueError(f"指标名必须是非空字符串，得到 {self.metric!r}")
        if self.op not in FILTER_OPS:
            raise ValueError(
                "未知比较运算符 "
                f"{self.op!r}（可选: {', '.join(repr(op) for op in FILTER_OPS)}）"
            )
        if isinstance(self.value, float) and math.isnan(self.value):
            raise ValueError(f"指标条件 {self.metric!r} 的阈值不能是 NaN")
        if self.value is None and self.op not in _EQUALITY_OPS:
            raise ValueError(
                f"比较运算符 {self.op!r} 需要非 None 阈值（指标 {self.metric!r} 得到 None）"
            )
        if isinstance(self.value, bool) and self.op not in _EQUALITY_OPS:
            raise ValueError(
                f"bool 阈值 {self.value!r} 只支持 == / !=（指标 {self.metric!r} 用了 {self.op!r}）"
            )


def _from_mapping(item: Mapping[str, Any]) -> MetricWhere:
    keys = set(item.keys())
    if keys != _MAPPING_KEYS:
        raise ValueError(
            "指标条件映射需要且只包含 metric / op / value 三个键，得到 "
            f"{sorted(str(k) for k in keys)!r}"
        )
    return MetricWhere(item["metric"], item["op"], item["value"])


def _from_triple(item: Any) -> MetricWhere:
    if not isinstance(item, (tuple, list)) or len(item) != 3 or not isinstance(item[0], str):
        raise ValueError(f"指标条件元组必须是 (metric, op, value) 三元组，得到 {item!r}")
    return MetricWhere(item[0], item[1], item[2])


def _where_item(item: Any) -> MetricWhere:
    if isinstance(item, MetricWhere):
        return item
    if isinstance(item, Mapping):
        return _from_mapping(item)
    if isinstance(item, (tuple, list)):
        return _from_triple(item)
    raise ValueError(_unsupported_where(item))


def _is_condition_item(item: Any) -> bool:
    if isinstance(item, (MetricWhere, Mapping)):
        return True
    return isinstance(item, (tuple, list)) and len(item) == 3 and isinstance(item[0], str)


def normalize_where(where: Any) -> Tuple[MetricWhere, ...]:
    """把多种写法的指标条件统一成 `MetricWhere` 元组（7.41，幂等）。

    接受：`None`（→ `()`）、`MetricWhere`、映射 `{"metric","op","value"}`（键必须恰好 3 个）、三元组
    `(metric, op, value)`（或等长 list）、以上元素的任意可迭代序列（多条之间 AND，保序）。字符串 / bytes /
    int 等单值报 `指标条件 ... 不支持（支持 MetricWhere(metric, op, value)、三元组 (metric, op, value) 或
    {"metric", "op", "value"} 映射）`；元组长度不对或首元素不是字符串报
    `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`；映射缺键 / 多键报
    `指标条件映射需要且只包含 metric / op / value 三个键，得到 [...]`。
    """
    if where is None:
        return ()
    if isinstance(where, MetricWhere):
        return (where,)
    if isinstance(where, Mapping):
        return (_from_mapping(where),)
    if isinstance(where, (str, bytes)):
        raise ValueError(_unsupported_where(where))
    if isinstance(where, (tuple, list)):
        if not where:
            return ()
        if len(where) == 3 and isinstance(where[0], str):
            return (_from_triple(where),)
        if any(_is_condition_item(item) for item in where):
            return tuple(_where_item(item) for item in where)
        raise ValueError(f"指标条件元组必须是 (metric, op, value) 三元组，得到 {where!r}")
    if isinstance(where, Iterable):
        return tuple(_where_item(item) for item in where)
    raise ValueError(_unsupported_where(where))


def describe_where(conditions: Sequence[MetricWhere]) -> str:
    """把条件序列格式化成报错文案里的 `m op v 且 ...`（空序列 → `（空）`）。"""
    if not conditions:
        return "（空）"
    return " 且 ".join(f"{cond.metric} {cond.op} {cond.value!r}" for cond in conditions)


FILTER_GRID_NO_CONDITIONS = "filter_grid 至少需要一个指标条件（where）"
"""7.42：`check_filter_where` 对空 `where` 的统一报错文案（四个 what-if / 代价-收益结果类共用）。"""


def check_filter_where(where: Any) -> Tuple[MetricWhere, ...]:
    """`filter_grid` 的 `where` 入口校验（7.42，供四个 what-if / 代价-收益结果类共用）。

    `normalize_where(where)` 归一后为空（`None` / `[]` / `()` / `set()` / 空迭代器）→
    `ValueError("filter_grid 至少需要一个指标条件（where）")`；否则返回归一后的 `MetricWhere` 元组。
    单条条件的格式 / 运算符合法性仍由 `normalize_where` / `MetricWhere` 给出。
    """
    conditions = normalize_where(where)
    if not conditions:
        raise ValueError(FILTER_GRID_NO_CONDITIONS)
    return conditions


def metric_matches(actual: Any, cond: MetricWhere) -> bool:
    """判断单个指标取值 `actual` 是否满足谓词 `cond`（7.41）。

    - `actual is None`：只认 `==` / `!=`（`==` → `cond.value is None`、`!=` → `cond.value is not None`）；
      大小比较报 `指标 '...' 在该点为 None，只支持 == / !=，不能用 '>='`；
    - `cond.value is None`（`actual` 非 None）：`==` → False、`!=` → True（构造期已禁止 None 配大小比较）；
    - `bool` 与 `bool`：只认 `==` / `!=`；一侧 bool 一侧非 bool 报
      `指标 '...' 的取值 True 是 bool，不能与 1 比较` / `指标 '...' 的阈值 True 是 bool，但取值 2 不是 bool`；
    - 其余：按 `cond.op` 比较；类型不可比较（`TypeError`，如 int 与 str 比大小）包成
      `指标 '...' 的取值 5 与阈值 'a' 无法比较（>=）`。`NaN` 取值按 Python 语义（只有 `!=` 为 True）。
    """
    if actual is None:
        if cond.op in _EQUALITY_OPS:
            return (actual == cond.value) if cond.op == "==" else (actual != cond.value)
        raise ValueError(
            f"指标 {cond.metric!r} 在该点为 None，只支持 == / !=，不能用 {cond.op!r}"
        )
    if cond.value is None:
        return cond.op == "!="
    if isinstance(actual, bool) or isinstance(cond.value, bool):
        if not (isinstance(actual, bool) and isinstance(cond.value, bool)):
            if isinstance(actual, bool):
                raise ValueError(
                    f"指标 {cond.metric!r} 的取值 {actual!r} 是 bool，不能与 {cond.value!r} 比较"
                )
            raise ValueError(
                f"指标 {cond.metric!r} 的阈值 {cond.value!r} 是 bool，但取值 {actual!r} 不是 bool"
            )
        return (actual == cond.value) if cond.op == "==" else (actual != cond.value)
    try:
        if cond.op == "==":
            return actual == cond.value
        if cond.op == "!=":
            return actual != cond.value
        if cond.op == "<":
            return actual < cond.value
        if cond.op == "<=":
            return actual <= cond.value
        if cond.op == ">":
            return actual > cond.value
        return actual >= cond.value
    except TypeError:
        raise ValueError(
            f"指标 {cond.metric!r} 的取值 {actual!r} 与阈值 {cond.value!r} 无法比较（{cond.op}）"
        ) from None


def filter_by_metrics(
    points: Iterable[Any],
    where: Any,
    *,
    metric_getter: Callable[[Any, str], Any],
) -> Tuple[Any, ...]:
    """按指标条件 AND 过滤点序列（7.41）。

    `points` 任意可迭代对象（点 / 行的顺序即结果顺序，对象直接复用）；`where` 经 `normalize_where` 统一
    （`None` / 空序列 → 全部保留）；`metric_getter(point, metric)` 返回该点的指标取值（未知指标由它自己
    抛错，文案与 `values()` 一致）。某条条件失败后不再对该点求后续条件的值（短路）。返回元组；不改入参。
    """
    conditions = normalize_where(where)
    kept: List[Any] = []
    for point in points:
        matched = True
        for cond in conditions:
            actual = metric_getter(point, cond.metric)
            if not metric_matches(actual, cond):
                matched = False
                break
        if matched:
            kept.append(point)
    return tuple(kept)


def narrow_axis_values(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Sequence[Any]],
    points: Iterable[Any],
) -> Dict[str, Tuple[Any, ...]]:
    """按保留下来的点收窄 `axis_values`（7.41；不删轴、每轴按原 `axis_values` 顺序只留出现过的取值）。

    点的轴取值取自 `point.params[轴名]`。返回新的 `轴名 → 取值元组` 字典（未出现的轴为空元组 `()`）。
    """
    kept = tuple(points)
    narrowed: Dict[str, Tuple[Any, ...]] = {}
    for name in axis_names:
        present = {point.params[name] for point in kept}
        narrowed[name] = tuple(value for value in axis_values[name] if value in present)
    return narrowed
