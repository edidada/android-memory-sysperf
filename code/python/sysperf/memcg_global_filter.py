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
- `filter_by_metrics(points, where, *, metric_getter)`：按指标条件过滤点序列，保持原顺序并复用对象，
  某条条件已定局时不再求值剩余分支（短路，避免无谓的取指标）；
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

7.43 把只支持「单指标比较 + 全部 AND」的过滤条件扩成布尔组合表达式（闭合 7.42 报告 §6 遗留 1）：
- 三个 frozen 布尔节点：`MetricNot(child)`（取反，双重取反自动消去）、`MetricAll(children)`（AND，嵌套展平、
  不能为空）、`MetricAny(children)`（OR，嵌套展平、不能为空）；孩子可以是 `MetricWhere` / 布尔节点 / 任何
  原始写法，构造期归一化；
- 映射写法新增 `{"all": [...]}` / `{"any": [...]}` / `{"not": <条件>}`（键必须恰好 1 个逻辑键，不能与
  metric / op / value 混写）；纯序列仍是隐式 AND；原始写法的逻辑嵌套层数上限 `FILTER_MAX_DEPTH = 32`；
- `normalize_filter(where)` → 归一后的表达式节点（`None` / 空序列 → `None`；单条 → 叶子 / 布尔节点；多条 →
  `MetricAll`；幂等）；`normalize_where` 保持 7.41 的「平铺 `MetricWhere` 元组」契约不变；
- `check_filter_expr(where)`：`filter_grid` 入口校验（`normalize_filter` 归一后为 `None` →
  `filter_grid 至少需要一个指标条件（where）`）；六个 `filter_grid` 均改用它；
- `describe_filter(node)`：叶子 `m op v`、`all` 用 ` 且 `、`any` 用 ` 或 `（复合孩子加圆括号）、`not` → `非(...)`、
  `None` → `（空）`；与 `describe_where` 对平铺条件输出逐字符一致；
- `filter_by_metrics` 升级为按表达式求值：AND 遇到假、OR 遇到真即短路（不再求值后续分支的指标），结果保序复用。

7.45 给过滤表达式加语法糖（闭合 7.44 报告 §6 遗留「`filter_grid` 仍缺正则 / 包含 / 区间语法糖」）：
- 五个 frozen 节点：`MetricBetween(metric, low, high)`（闭区间 `low <= x <= high`，`low` / `high` 可为 `None` 表示该侧
  不设界，但不能同时为 `None`；阈值 `bool` / 非数值 / `NaN` 或 `low > high` 构造期报 `ValueError`）、
  `MetricContains(metric, text)`、`MetricStartswith(metric, text)`、`MetricEndswith(metric, text)`（文本必须是非空
  `str`，区分大小写）、`MetricRegex(metric, pattern)`（非空 `str`，构造期 `re.compile`，非法模式报
  `语法糖条件 'regex' 的模式 ... 无法编译: ...`，求值用 `re.search`，支持 `(?i)` 等内联标志）；
- `FILTER_SUGAR_OPS = ("between", "contains", "startswith", "endswith", "regex")`；`FILTER_OPS` 6 个比较运算符、
  `MetricWhere` 的校验与全部旧报错文案不变（`normalize_where` 平铺契约不接受语法糖，仍报
  `未知比较运算符 'between'（可选: '==', '!=', '<', '<=', '>', '>='）`）；
- 写法：三元组 `(metric, op, value)`（`between` 的 value 必须是 `(下界, 上界)` 二元组，否则报
  `区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 ...`）、映射
  `{"metric", "op", "value"}`、或直接传节点；可放进 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` 与序列
  （隐式 AND）任意嵌套并展平，`normalize_filter` 对语法糖节点原样返回（幂等）；`_is_filter_item` 认识五个节点；
- `sugar_matches(actual, node)`（`_eval_node` 新增分支调用）：`actual is None` → 一律 `False` 不报错；`MetricBetween`
  对 `bool` 报 `指标 '...' 的取值 True 是 bool，不能用于 between 区间比较`、非数值报
  `指标 '...' 的取值 'x' 不是数值，不能用 between`、`NaN` → `False`；文本 / 正则节点对非字符串报
  `指标 '...' 的取值 5 不是字符串，不能用 contains`（`startswith` / `endswith` / `regex` 同）；
- `describe_filter` / `_describe_node` 追加语法糖格式：`m between [lo, hi]`（`None` 边界照 `repr` 输出 `None`）、
  `m contains 'x'` / `m startswith 'x'` / `m endswith 'x'` / `m regex '^x'`，在 `MetricAll` / `MetricAny` 里按叶子处理
  （不加圆括号）；`_describe_operand` 把五个语法糖节点与 `MetricWhere` 一样视为叶子；
- 六个 `filter_grid` 一行不改即获得语法糖（都经 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`），
  六个模块同样导出 `MetricBetween / MetricContains / MetricStartswith / MetricEndswith / MetricRegex`。

7.47 给过滤表达式加算术子表达式与跨指标比较（闭合 7.46 报告 §6 遗留「`filter_grid` 只能拿单个指标和字面量比」）：
- `FILTER_ARITH_OPS = ("+", "-", "*", "/")`；两个 frozen 节点：`MetricBinary(op, left, right)`（算术子表达式，操作数是
  非空指标名 / 有限数值 / 另一个 `MetricBinary`；未知运算符、空指标名、`bool`、`NaN` / `inf`、其它类型构造期报
  `ValueError`）与 `MetricCompare(left, op, right)`（`op` ∈ `FILTER_OPS` 的跨指标 / 表达式比较；两侧是同样的算术
  操作数，字符串一律视作指标名，字符串常量比较仍用 `MetricWhere`）；
- `_arith_value(operand, point, metric_getter)`（`_compare_matches` 调用）：指标名经 `metric_getter` 取成 `float`，
  `None` → `指标 '...' 在该点为 None，不能用于算术表达式`、`bool` → `... 是 bool，不能用算术表达式`、非数值 →
  `... 不是数值，不能用算术表达式`、`NaN` → `指标 '...' 在该点为 NaN，不能用于算术表达式`；`MetricBinary` 先左后右
  递归求值（左操作数报错优先），`/` 且右侧 == 0 → `算术表达式除数不能为 0`；
- 写法：直接传 `MetricCompare` 节点（可放进 `all / any / not` 映射与序列任意嵌套），`normalize_filter` 对
  `MetricCompare` 原样返回、`_is_filter_item` 认识它；`MetricBinary` 不能直接当过滤条件（`normalize_filter` 报
  `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`）；`normalize_where` 平铺契约仍不接受
  `MetricCompare`（`指标条件 MetricCompare(...) 不支持（...）`）；
- `describe_filter` / `_describe_node` 追加 `MetricCompare`：`_describe_arith` 把指标名原样、数值 `repr`、`MetricBinary`
  写成 `(左 op 右)` 再拼 `左 op 右`（如 `(kills + backpressure_steps) > 9`、`free_kb >= (3250 / 2)`）；`_describe_operand`
  把 `MetricCompare` 当叶子（在 `all / any` 里不加圆括号）；
- 六个 `filter_grid` 一行不改即获得算术子表达式与跨指标比较（都经 `normalize_filter` / `check_filter_expr` +
  `filter_by_metrics`），六个模块同样导出 `MetricBinary / MetricCompare`（常量 `FILTER_ARITH_OPS` 在 `memcg_global_filter`）。

7.48 给算术操作数加标量函数子表达式（闭合 7.47 报告 §6 遗留 1 后半的「无 min / max / abs / round 等标量函数」）：
- `FILTER_FUNC_ARITY = {"abs": 1, "round": 1, "floor": 1, "ceil": 1, "sqrt": 1, "min": 2, "max": 2, "clamp": 3}`
  与 `FILTER_FUNC_NAMES = tuple(FILTER_FUNC_ARITY)`（顺序即报错可选列表）；
- frozen 节点 `MetricCall(name, *args)`（`args` 存成元组，字段 `(name, args)`；也是算术操作数，可嵌进
  `MetricBinary` / `MetricCall` / `MetricCompare`，可任意嵌套）：构造期校验函数名（未知报
  `未知算术函数 'log'（可选: 'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max', 'clamp'）`）、参数个数
  （报 `算术函数 'min' 需要 2 个参数，得到 1 个`）、每个参数走 `_check_arith_operand`（7.47 报错文案不变，
  `MetricBinary 节点` 一条不列出 `MetricCall`）；`MetricCall` **不能直接当过滤条件**（`normalize_filter` 报
  `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
- `_arith_value` 新增 `MetricCall` 分支 `_call_value(call, point, metric_getter)`：实参先左后右求成 `float`
  （左侧报错优先），`abs(x)` → `abs(x)`；`round(x)` → `float(round(x))`（Python 内置 round 的银行家舍入：`round(2.5)
  == 2.0`、`round(3.5) == 4.0`）；`floor(x)` → `float(math.floor(x))`；`ceil(x)` → `float(math.ceil(x))`；
  `sqrt(x)` → `math.sqrt(x)`（负数报 `算术函数 'sqrt' 的参数不能为负，得到 -4.0`）；`min(a, b)` / `max(a, b)`；
  `clamp(x, lo, hi)` → `min(max(x, lo), hi)`（`lo > hi` 报 `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`）；
- `_describe_arith` 追加 `MetricCall`：`名(参1, 参2, ...)`（实参按 `_describe_arith` 各自描述，嵌套算术子式仍带
  自己的括号，如 `abs((kills - 1))`、`clamp((kills + steps), 0, 10)`、`max(min(a, b), abs(c))`）；
- 写法与旧契约：`MetricCompare` 两侧仍是算术操作数，六个 `filter_grid` 一行不改即支持；`FILTER_OPS` /
  `FILTER_ARITH_OPS` / 语法糖 / `MetricWhere` / `normalize_where` 旧契约与 7.47 报错文案不变；六个模块同样导出
  `MetricCall`（常量 `FILTER_FUNC_ARITY / FILTER_FUNC_NAMES` 在 `memcg_global_filter`）。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")
"""`MetricWhere.op` 支持的 6 个比较运算符（顺序即报错提示里的可选列表）。"""

FILTER_SUGAR_OPS = ("between", "contains", "startswith", "endswith", "regex")
"""7.45：过滤表达式的语法糖运算符（闭区间 `between`、字符串 `contains / startswith / endswith`、正则 `regex`）；`FILTER_OPS` 的 6 个比较运算符不变。"""

FILTER_LOGIC_KEYS = ("all", "any", "not")
"""7.43：布尔组合条件的映射写法关键字（`{"all": [...]}` AND / `{"any": [...]}` OR / `{"not": <条件>}` NOT）。"""

FILTER_ARITH_OPS = ("+", "-", "*", "/")
"""7.47：过滤表达式算术子表达式的运算符（加 / 减 / 乘 / 除），用于 `MetricBinary` 与 `MetricCompare` 的数值操作数树。"""

FILTER_FUNC_ARITY = {
    "abs": 1,
    "round": 1,
    "floor": 1,
    "ceil": 1,
    "sqrt": 1,
    "min": 2,
    "max": 2,
    "clamp": 3,
}
"""7.48：过滤表达式算术子表达式的标量函数（函数名 → 参数个数），用于 `MetricCall`。"""

FILTER_FUNC_NAMES = tuple(FILTER_FUNC_ARITY)
"""7.48：标量函数名（按 `FILTER_FUNC_ARITY` 定义顺序，报错可选列表用）。"""

FILTER_MAX_DEPTH = 32
"""7.43：原始写法（映射 / 序列）的逻辑嵌套层数上限，超过报 `指标条件嵌套超过最大深度 32`。"""

_EQUALITY_OPS = ("==", "!=")
_MAPPING_KEYS = frozenset({"metric", "op", "value"})
_LOGIC_KEYS = frozenset(FILTER_LOGIC_KEYS)
_SUGAR_OPS = frozenset(FILTER_SUGAR_OPS)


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


def _is_filter_item(item: Any) -> bool:
    """7.43：`item` 能否作为过滤表达式序列里的一个元素（叶子 / 节点 / 逻辑映射 / 三元组）；7.45 起五个语法糖节点也算；7.47 起 `MetricCompare` 也算。"""
    if isinstance(item, (MetricWhere, MetricCompare, MetricNot, MetricAll, MetricAny, Mapping)):
        return True
    if _is_sugar_node(item):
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

    7.43 起本函数仍只接受平铺的 `MetricWhere` 条件（布尔组合请用 `normalize_filter`）。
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
"""7.42：`check_filter_where` / `check_filter_expr` 对空 `where` 的统一报错文案（六个 filter_grid 共用）。"""


def check_filter_where(where: Any) -> Tuple[MetricWhere, ...]:
    """`filter_grid` 的 `where` 入口校验（7.42，只接受平铺指标条件；7.43 起 `filter_grid` 改用 `check_filter_expr`）。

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


# ---------------------------------------------------------------------------
# 7.43：布尔组合表达式节点（MetricNot / MetricAll / MetricAny）与归一化
# ---------------------------------------------------------------------------


def _normalize_children(keyword: str, raw: Any) -> Tuple[Any, ...]:
    """把 `MetricAll` / `MetricAny` 的孩子序列归一成节点元组（展平同类型嵌套、不能为空）。"""
    if isinstance(raw, (str, bytes, Mapping)) or not isinstance(raw, Iterable):
        raise ValueError(f"逻辑条件 {keyword} 需要子条件序列，得到 {raw!r}")
    items = list(raw)
    if not items:
        raise ValueError(f"逻辑条件 {keyword} 至少需要一个子条件")
    out: List[Any] = []
    for item in items:
        node = normalize_filter(item)
        if node is None:
            raise ValueError(f"逻辑条件 {keyword} 的子条件不能为空，得到 {item!r}")
        if keyword == "all" and isinstance(node, MetricAll):
            out.extend(node.children)
        elif keyword == "any" and isinstance(node, MetricAny):
            out.extend(node.children)
        else:
            out.append(node)
    return tuple(out)


@dataclass(frozen=True)
class MetricNot:
    """布尔取反节点（7.43）：`非(child)`。

    `child` 可以是 `MetricWhere` / `MetricNot` / `MetricAll` / `MetricAny`，或任何 `normalize_filter` 接受的
    原始写法；构造期归一化。`None` / 空序列报 `逻辑条件 not 需要一个子条件，得到 ...`。
    `MetricNot(MetricNot(x))` 构造后仍是两层节点，经 `normalize_filter` / `filter_by_metrics`（以及六个
    `filter_grid`）会消去双重取反得到 `x`；奇数层则得到 `MetricNot(x)`。
    """

    child: Any

    def __post_init__(self) -> None:
        node = normalize_filter(self.child)
        if node is None:
            raise ValueError(f"逻辑条件 not 需要一个子条件，得到 {self.child!r}")
        object.__setattr__(self, "child", node)


def _normalize_not(node: MetricNot) -> Any:
    """消去 `MetricNot` 的偶数层嵌套（`非(非(x))` → `x`），奇数层保留一层 `MetricNot`。"""
    depth = 0
    cur: Any = node
    while isinstance(cur, MetricNot):
        depth += 1
        cur = cur.child
    cur = normalize_filter(cur)
    if depth % 2 == 0:
        return cur
    return MetricNot(cur)


@dataclass(frozen=True)
class MetricAll:
    """布尔合取节点（7.43）：全部孩子为真。

    `children` 必须是非空的子条件序列（不能是 str / bytes / 映射）；孩子构造期归一化，嵌套的 `MetricAll`
    被展平。`MetricAll(())` 报 `逻辑条件 all 至少需要一个子条件`；非序列报
    `逻辑条件 all 需要子条件序列，得到 ...`；孩子为空（`None` / 空序列）报 `逻辑条件 all 的子条件不能为空，得到 ...`。
    """

    children: Tuple[Any, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", _normalize_children("all", self.children))


@dataclass(frozen=True)
class MetricAny:
    """布尔析取节点（7.43）：任一孩子为真（校验与展平规则同 `MetricAll`，关键字为 `any`）。"""

    children: Tuple[Any, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", _normalize_children("any", self.children))


# ---------------------------------------------------------------------------
# 7.45：过滤表达式语法糖节点（区间 between / 字符串 contains·startswith·endswith / 正则 regex）
# ---------------------------------------------------------------------------


def _check_sugar_metric(metric: Any) -> None:
    if not isinstance(metric, str) or not metric:
        raise ValueError(f"指标名必须是非空字符串，得到 {metric!r}")


def _check_sugar_text(text: Any, op: str) -> None:
    if not isinstance(text, str) or not text:
        raise ValueError(
            f"语法糖条件 {op!r} 的文本必须是非空字符串，得到 {text!r}"
        )


@dataclass(frozen=True)
class MetricBetween:
    """区间语法糖节点（7.45）：`low <= 指标 <= high`（闭区间，`low` / `high` 可为 `None` 表示该侧不设界）。

    - `metric` 非空字符串；`low` / `high` 必须是数值或 `None`（`bool` 不算数值）、不能是 `NaN`，且至少给出一端
      （`(None, None)` 报 `区间条件至少需要下界或上界之一（指标 '...' 得到 (None, None)）`）；
      `low > high` 报 `区间条件 '...' 的下界 5 不能大于上界 3`（相等允许，退化成单点区间）；
    - 求值见 `sugar_matches`：取值 `None` → `False`（不报错）、`NaN` → `False`、`bool` / 非数值报错、区间内（含端点）
      → `True`；三元组 / 映射写法 `(metric, "between", (low, high))`。
    """

    metric: str
    low: Optional[float]
    high: Optional[float]

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        for bound in (self.low, self.high):
            if bound is None:
                continue
            if isinstance(bound, bool) or not isinstance(bound, (int, float)):
                raise ValueError(
                    f"指标条件 {self.metric!r} 的区间阈值必须是数值或 None，得到 {bound!r}"
                )
            if math.isnan(bound):
                raise ValueError(f"指标条件 {self.metric!r} 的区间阈值不能是 NaN")
        if self.low is None and self.high is None:
            raise ValueError(
                f"区间条件至少需要下界或上界之一（指标 {self.metric!r} 得到 (None, None)）"
            )
        if self.low is not None and self.high is not None and self.low > self.high:
            raise ValueError(
                f"区间条件 {self.metric!r} 的下界 {self.low!r} 不能大于上界 {self.high!r}"
            )


@dataclass(frozen=True)
class MetricContains:
    """字符串包含语法糖节点（7.45）：指标取值为 `str` 且包含子串 `text`（区分大小写）。

    `text` 必须是非空 `str`（否则报 `语法糖条件 'contains' 的文本必须是非空字符串，得到 ...`）；
    求值见 `sugar_matches`：`None` → `False`、非字符串报错。
    """

    metric: str
    text: str

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        _check_sugar_text(self.text, "contains")


@dataclass(frozen=True)
class MetricStartswith:
    """字符串前缀语法糖节点（7.45）：指标取值为 `str` 且以 `text` 开头（区分大小写，校验同 `MetricContains`）。"""

    metric: str
    text: str

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        _check_sugar_text(self.text, "startswith")


@dataclass(frozen=True)
class MetricEndswith:
    """字符串后缀语法糖节点（7.45）：指标取值为 `str` 且以 `text` 结尾（区分大小写，校验同 `MetricContains`）。"""

    metric: str
    text: str

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        _check_sugar_text(self.text, "endswith")


@dataclass(frozen=True)
class MetricRegex:
    """正则匹配语法糖节点（7.45）：指标取值为 `str` 且 `re.search(pattern, 取值)` 命中（区分大小写，支持 `(?i)` 等内联标志）。

    `pattern` 必须是非空 `str`（报 `语法糖条件 'regex' 的模式必须是非空字符串，得到 ...`），构造期 `re.compile`
    （非法模式报 `语法糖条件 'regex' 的模式 '[' 无法编译: ...`）；编译结果缓存在非字段属性 `_compiled`
    （`eq` / `hash` 只看 `metric` 与 `pattern`）。求值见 `sugar_matches`：`None` → `False`、非字符串报错。
    """

    metric: str
    pattern: str

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        if not isinstance(self.pattern, str) or not self.pattern:
            raise ValueError(
                f"语法糖条件 'regex' 的模式必须是非空字符串，得到 {self.pattern!r}"
            )
        try:
            compiled = re.compile(self.pattern)
        except re.error as exc:
            raise ValueError(
                f"语法糖条件 'regex' 的模式 {self.pattern!r} 无法编译: {exc}"
            ) from None
        object.__setattr__(self, "_compiled", compiled)


def _is_sugar_node(node: Any) -> bool:
    """7.45：是否为语法糖节点（`MetricBetween` / `MetricContains` / `MetricStartswith` / `MetricEndswith` / `MetricRegex`）。"""
    return isinstance(
        node,
        (MetricBetween, MetricContains, MetricStartswith, MetricEndswith, MetricRegex),
    )


def _sugar_node(metric: Any, op: str, value: Any) -> Any:
    """按语法糖运算符 `op` 构造节点（三元组 / 映射写法的公共入口，7.45）。

    `between` 的 `value` 必须是 `(下界, 上界)` 二元组（tuple / list，长度 2，不能是 str / bytes），否则报
    `区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 ...`；
    未知 `op` 报 `未知的语法糖运算符 ...（可选: ...）`（正常不可达，调用方已判 `op in _SUGAR_OPS`）。
    """
    _check_sugar_metric(metric)
    if op == "between":
        if (
            isinstance(value, (str, bytes))
            or not isinstance(value, (tuple, list))
            or len(value) != 2
        ):
            raise ValueError(
                "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，"
                f"得到 {value!r}"
            )
        return MetricBetween(metric, value[0], value[1])
    if op == "contains":
        return MetricContains(metric, value)
    if op == "startswith":
        return MetricStartswith(metric, value)
    if op == "endswith":
        return MetricEndswith(metric, value)
    if op == "regex":
        return MetricRegex(metric, value)
    raise ValueError(
        f"未知的语法糖运算符 {op!r}（可选: {', '.join(repr(o) for o in FILTER_SUGAR_OPS)}）"
    )


def sugar_matches(actual: Any, node: Any) -> bool:
    """判断单个指标取值 `actual` 是否满足语法糖节点 `node`（7.45）。

    - 所有语法糖节点：`actual is None` → `False`（不报错，`None` 一律不匹配）；
    - `MetricBetween`：`NaN` → `False`；`bool` 报 `指标 '...' 的取值 True 是 bool，不能用于 between 区间比较`；
      非数值（`str` / `list` 等）报 `指标 '...' 的取值 'x' 不是数值，不能用 between`；否则闭区间
      `low <= actual <= high`（`None` 一侧不设界）；
    - `MetricContains` / `MetricStartswith` / `MetricEndswith`：非字符串报
      `指标 '...' 的取值 5 不是字符串，不能用 contains`（`startswith` / `endswith` 同）；否则子串包含 /
      前缀 / 后缀（区分大小写）；
    - `MetricRegex`：非字符串报 `指标 '...' 的取值 7 不是字符串，不能用 regex`；否则 `re.search(pattern, actual)`
      是否命中；
    - 其它节点报 `不支持的语法糖节点 ...`。
    """
    if isinstance(node, MetricBetween):
        if actual is None:
            return False
        if isinstance(actual, bool):
            raise ValueError(
                f"指标 {node.metric!r} 的取值 {actual!r} 是 bool，不能用于 between 区间比较"
            )
        if not isinstance(actual, (int, float)):
            raise ValueError(
                f"指标 {node.metric!r} 的取值 {actual!r} 不是数值，不能用 between"
            )
        if isinstance(actual, float) and math.isnan(actual):
            return False
        if node.low is not None and actual < node.low:
            return False
        if node.high is not None and actual > node.high:
            return False
        return True
    if isinstance(node, (MetricContains, MetricStartswith, MetricEndswith)):
        if isinstance(node, MetricContains):
            op = "contains"
        elif isinstance(node, MetricStartswith):
            op = "startswith"
        else:
            op = "endswith"
        if actual is None:
            return False
        if not isinstance(actual, str):
            raise ValueError(
                f"指标 {node.metric!r} 的取值 {actual!r} 不是字符串，不能用 {op}"
            )
        if op == "contains":
            return node.text in actual
        if op == "startswith":
            return actual.startswith(node.text)
        return actual.endswith(node.text)
    if isinstance(node, MetricRegex):
        if actual is None:
            return False
        if not isinstance(actual, str):
            raise ValueError(
                f"指标 {node.metric!r} 的取值 {actual!r} 不是字符串，不能用 regex"
            )
        return node._compiled.search(actual) is not None
    raise ValueError(f"不支持的语法糖节点 {node!r}")


# ---------------------------------------------------------------------------
# 7.47：算术子表达式（MetricBinary）与跨指标 / 表达式比较（MetricCompare）
# ---------------------------------------------------------------------------


def _check_arith_operand(value: Any) -> None:
    """校验算术操作数（7.47；7.48 起 `MetricCall` 也算）：非空指标名 / 有限数值（`bool` 不算）/ `MetricBinary` /
    `MetricCall` 节点，其它一律报错（文案沿用 7.47，不列出 `MetricCall`）。"""
    if isinstance(value, (MetricBinary, MetricCall)):
        return
    if isinstance(value, str):
        if not value:
            raise ValueError(f"算术表达式里的指标名必须是非空字符串，得到 {value!r}")
        return
    if isinstance(value, bool):
        raise ValueError(f"算术表达式操作数不能是 bool，得到 {value!r}")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError(f"算术表达式操作数必须是有限数值，得到 {value!r}")
        return
    raise ValueError(
        f"算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 {value!r}"
    )


@dataclass(frozen=True)
class MetricBinary:
    """算术子表达式节点（7.47）：`left <op> right`，`op` ∈ `FILTER_ARITH_OPS`（`+` / `-` / `*` / `/`）。

    - `left` / `right`：算术操作数 —— 非空字符串（指标名）、有限数值（`int` / `float`，`bool` 不算）、另一个
      `MetricBinary` 或 `MetricCall`（7.48）节点；`left` / `right` 只是描述用字段名，构造顺序是
      `MetricBinary(op, left, right)`；
    - 构造期报错：未知运算符 `未知算术运算符 '%'（可选: '+', '-', '*', '/'）`；空指标名
      `算术表达式里的指标名必须是非空字符串，得到 ''`；`bool` `算术表达式操作数不能是 bool，得到 True`；
      `NaN` / `inf` `算术表达式操作数必须是有限数值，得到 nan`；其它类型
      `算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None`；
    - `MetricBinary` 只是数值操作数，**不能直接当过滤条件**（请用 `MetricCompare` 比较，否则 `normalize_filter`
      报 `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`）。
    """

    op: str
    left: Any
    right: Any

    def __post_init__(self) -> None:
        if self.op not in FILTER_ARITH_OPS:
            raise ValueError(
                "未知算术运算符 "
                f"{self.op!r}（可选: {', '.join(repr(op) for op in FILTER_ARITH_OPS)}）"
            )
        _check_arith_operand(self.left)
        _check_arith_operand(self.right)


@dataclass(frozen=True, init=False)
class MetricCall:
    """标量函数子表达式节点（7.48）：`name(arg1, arg2, ...)`，`name` ∈ `FILTER_FUNC_NAMES`。

    - 构造写法是 `MetricCall(name, *args)`：字段为 `name`（函数名）与 `args`（实参元组），可用 `==` / `hash` 比较；
    - 每个实参都是算术操作数 —— 非空字符串（指标名）、有限数值（`bool` 不算）、`MetricBinary` 或另一个
      `MetricCall`（可任意嵌套）；校验与报错文案沿用 7.47（`_check_arith_operand`，文案不列出 `MetricCall`）；
    - 构造期报错：未知函数名 `未知算术函数 'log'（可选: 'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max',
      'clamp'）`；参数个数不对 `算术函数 'min' 需要 2 个参数，得到 1 个`；
    - 语义（求值见 `_call_value`，实参先左后右求成 `float`，左侧报错优先）：`abs(x)`；`round(x)` = `float(round(x))`
      （Python 内置 round 的银行家舍入：`round(2.5) == 2.0`、`round(3.5) == 4.0`）；`floor(x)` = `float(math.floor(x))`；
      `ceil(x)` = `float(math.ceil(x))`；`sqrt(x)` = `math.sqrt(x)`（负数报 `算术函数 'sqrt' 的参数不能为负，得到 -4.0`）；
      `min(a, b)` / `max(a, b)`；`clamp(x, lo, hi)` = `min(max(x, lo), hi)`（`lo > hi` 报
      `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`）；
    - `MetricCall` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    name: str
    args: Tuple[Any, ...]

    def __init__(self, name: str, *args: Any) -> None:
        if not isinstance(name, str) or name not in FILTER_FUNC_ARITY:
            raise ValueError(
                "未知算术函数 "
                f"{name!r}（可选: {', '.join(repr(n) for n in FILTER_FUNC_NAMES)}）"
            )
        arity = FILTER_FUNC_ARITY[name]
        if len(args) != arity:
            raise ValueError(f"算术函数 {name!r} 需要 {arity} 个参数，得到 {len(args)} 个")
        for arg in args:
            _check_arith_operand(arg)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "args", tuple(args))


@dataclass(frozen=True)
class MetricCompare:
    """跨指标 / 算术表达式比较节点（7.47）：`left <op> right`，`op` ∈ `FILTER_OPS`（6 个比较运算符）。

    - `left` / `right`：算术操作数（非空指标名 / 有限数值 / `MetricBinary` / `MetricCall`），校验口径与报错文案同 `MetricBinary`；
      字符串一律视作指标名（字符串常量比较仍用 `MetricWhere`）；未知运算符报
      `未知比较运算符 '~'（可选: '==', '!=', '<', '<=', '>', '>='）`；
    - 求值见 `_compare_matches`：两侧各按 `_arith_value` 取成 `float` 后按 `op` 比较；指标取值为 `None` / `bool` /
      非数值 / `NaN`、`/` 右侧为 0 都抛 `ValueError`（`算术表达式除数不能为 0`）；
    - 可作为 `normalize_filter` / `check_filter_expr` 的表达式（原样返回），并放进 `all` / `any` / `not` 与序列任意嵌套。
    """

    left: Any
    op: str
    right: Any

    def __post_init__(self) -> None:
        if self.op not in FILTER_OPS:
            raise ValueError(
                "未知比较运算符 "
                f"{self.op!r}（可选: {', '.join(repr(op) for op in FILTER_OPS)}）"
            )
        _check_arith_operand(self.left)
        _check_arith_operand(self.right)


def _arith_value(operand: Any, point: Any, metric_getter: Callable[[Any, str], Any]) -> float:
    """求算术操作数在 `point` 上的数值（7.47；7.48 起支持 `MetricCall`）。

    - `MetricCall`：交给 `_call_value`（实参先左后右求值，左侧报错优先，再按函数名计算）；
    - `MetricBinary`：先求左再求右（左操作数的报错优先），`/` 且右侧数值 == 0 报 `算术表达式除数不能为 0`；
    - `str`（指标名）：经 `metric_getter` 取实际值；`None` → `指标 '...' 在该点为 None，不能用于算术表达式`；
      `bool` → `指标 '...' 的取值 True 是 bool，不能用算术表达式`；非数值 →
      `指标 '...' 的取值 'x' 不是数值，不能用算术表达式`；`NaN` → `指标 '...' 在该点为 NaN，不能用于算术表达式`；
    - 数值常量（构造期已校验有限）→ `float(operand)`。
    """
    if isinstance(operand, MetricCall):
        return _call_value(operand, point, metric_getter)
    if isinstance(operand, MetricBinary):
        left = _arith_value(operand.left, point, metric_getter)
        right = _arith_value(operand.right, point, metric_getter)
        if operand.op == "+":
            return left + right
        if operand.op == "-":
            return left - right
        if operand.op == "*":
            return left * right
        if right == 0:
            raise ValueError("算术表达式除数不能为 0")
        return left / right
    if isinstance(operand, str):
        actual = metric_getter(point, operand)
        if actual is None:
            raise ValueError(f"指标 {operand!r} 在该点为 None，不能用于算术表达式")
        if isinstance(actual, bool):
            raise ValueError(f"指标 {operand!r} 的取值 {actual!r} 是 bool，不能用算术表达式")
        if not isinstance(actual, (int, float)):
            raise ValueError(f"指标 {operand!r} 的取值 {actual!r} 不是数值，不能用算术表达式")
        if isinstance(actual, float) and math.isnan(actual):
            raise ValueError(f"指标 {operand!r} 在该点为 NaN，不能用于算术表达式")
        return float(actual)
    return float(operand)


def _call_value(
    call: MetricCall, point: Any, metric_getter: Callable[[Any, str], Any]
) -> float:
    """求标量函数子表达式 `MetricCall` 在 `point` 上的数值（7.48）。

    实参先左后右递归 `_arith_value` 求成 `float`（左侧报错优先），再按 `call.name` 计算：`abs` / `round`（Python
    内置 round 的银行家舍入，`float(round(x))`）/ `floor` / `ceil` / `sqrt`（负数报
    `算术函数 'sqrt' 的参数不能为负，得到 ...`）/ `min` / `max` / `clamp`（`lo > hi` 报
    `算术函数 'clamp' 的下界 ... 不能大于上界 ...`）。
    """
    values = [_arith_value(arg, point, metric_getter) for arg in call.args]
    name = call.name
    if name == "abs":
        return abs(values[0])
    if name == "round":
        return float(round(values[0]))
    if name == "floor":
        return float(math.floor(values[0]))
    if name == "ceil":
        return float(math.ceil(values[0]))
    if name == "sqrt":
        value = values[0]
        if value < 0:
            raise ValueError(f"算术函数 'sqrt' 的参数不能为负，得到 {value!r}")
        return math.sqrt(value)
    if name == "min":
        return min(values[0], values[1])
    if name == "max":
        return max(values[0], values[1])
    value, low, high = values
    if low > high:
        raise ValueError(f"算术函数 'clamp' 的下界 {low!r} 不能大于上界 {high!r}")
    return min(max(value, low), high)


def _compare_matches(
    node: MetricCompare, point: Any, metric_getter: Callable[[Any, str], Any]
) -> bool:
    """判定 `MetricCompare` 在 `point` 上是否成立（7.47）：两侧各求成 `float` 后按 `op` 比较（先左后右）。"""
    left = _arith_value(node.left, point, metric_getter)
    right = _arith_value(node.right, point, metric_getter)
    if node.op == "==":
        return left == right
    if node.op == "!=":
        return left != right
    if node.op == "<":
        return left < right
    if node.op == "<=":
        return left <= right
    if node.op == ">":
        return left > right
    return left >= right


def _describe_arith(node: Any) -> str:
    """算术操作数文案（7.47；7.48 起含 `MetricCall`）：指标名原样、数值用 `repr`、`MetricBinary` → `(左 op 右)`
    （嵌套二元子式自己带括号）、`MetricCall` → `名(参1, 参2, ...)`（实参按 `_describe_arith` 各自描述）。"""
    if isinstance(node, MetricCall):
        return f"{node.name}({', '.join(_describe_arith(arg) for arg in node.args)})"
    if isinstance(node, MetricBinary):
        return f"({_describe_arith(node.left)} {node.op} {_describe_arith(node.right)})"
    if isinstance(node, str):
        return node
    return repr(node)


def _filter_from_triple(item: Any) -> Any:
    """7.45：表达式三元组 `(metric, op, value)`——`op` ∈ `FILTER_SUGAR_OPS` 构造语法糖节点，否则交给 `_from_triple`（`MetricWhere`）。"""
    if not isinstance(item, (tuple, list)) or len(item) != 3 or not isinstance(item[0], str):
        raise ValueError(f"指标条件元组必须是 (metric, op, value) 三元组，得到 {item!r}")
    metric, op, value = item
    if isinstance(op, str) and op in _SUGAR_OPS:
        return _sugar_node(metric, op, value)
    return MetricWhere(metric, op, value)


def _filter_from_mapping(item: Mapping[str, Any], depth: int) -> Any:
    """映射写法的过滤条件：`{"metric","op","value"}` 叶子，或 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}`。"""
    keys = set(item.keys())
    logic = keys & _LOGIC_KEYS
    if logic:
        if len(keys) != 1:
            raise ValueError(
                "逻辑条件映射需要且只包含 all / any / not 之一，得到 "
                f"{sorted(str(k) for k in keys)!r}"
            )
        key = next(iter(logic))
        raw = item[key]
        if key == "not":
            node = _normalize_filter(raw, depth + 1)
            if node is None:
                raise ValueError(f"逻辑条件 not 需要一个子条件，得到 {raw!r}")
            return _normalize_not(MetricNot(node))
        if isinstance(raw, (str, bytes, Mapping)) or not isinstance(raw, Iterable):
            raise ValueError(f"逻辑条件 {key} 需要子条件序列，得到 {raw!r}")
        items = list(raw)
        if not items:
            raise ValueError(f"逻辑条件 {key} 至少需要一个子条件")
        nodes: List[Any] = []
        for child in items:
            node = _normalize_filter(child, depth + 1)
            if node is None:
                raise ValueError(f"逻辑条件 {key} 的子条件不能为空，得到 {child!r}")
            if key == "all" and isinstance(node, MetricAll):
                nodes.extend(node.children)
            elif key == "any" and isinstance(node, MetricAny):
                nodes.extend(node.children)
            else:
                nodes.append(node)
        return MetricAll(tuple(nodes)) if key == "all" else MetricAny(tuple(nodes))
    if keys == _MAPPING_KEYS:
        op = item["op"]
        if isinstance(op, str) and op in _SUGAR_OPS:
            return _sugar_node(item["metric"], op, item["value"])
    return _from_mapping(item)


def _sequence_node(items: Sequence[Any], depth: int) -> Optional[Any]:
    """序列写法 = 隐式 AND：单个元素直接返回该节点，多个元素包成 `MetricAll`。"""
    nodes: List[Any] = []
    for item in items:
        node = _normalize_filter(item, depth)
        if node is None:
            raise ValueError(_unsupported_where(item))
        nodes.append(node)
    if not nodes:
        return None
    if len(nodes) == 1:
        return nodes[0]
    return MetricAll(tuple(nodes))


def _normalize_filter(where: Any, depth: int) -> Optional[Any]:
    if depth > FILTER_MAX_DEPTH:
        raise ValueError(f"指标条件嵌套超过最大深度 {FILTER_MAX_DEPTH}")
    if where is None:
        return None
    if isinstance(where, MetricWhere):
        return where
    if isinstance(where, MetricCompare):
        return where
    if isinstance(where, (MetricBinary, MetricCall)):
        raise ValueError(
            f"算术节点 {_describe_arith(where)} 不能直接作为过滤条件，请用 MetricCompare 比较"
        )
    if _is_sugar_node(where):
        return where
    if isinstance(where, MetricNot):
        return _normalize_not(where)
    if isinstance(where, (MetricAll, MetricAny)):
        return where
    if isinstance(where, Mapping):
        return _filter_from_mapping(where, depth)
    if isinstance(where, (str, bytes)):
        raise ValueError(_unsupported_where(where))
    if isinstance(where, (tuple, list)):
        if not where:
            return None
        if len(where) == 3 and isinstance(where[0], str):
            return _filter_from_triple(where)
        if any(_is_filter_item(item) for item in where):
            return _sequence_node(where, depth)
        raise ValueError(f"指标条件元组必须是 (metric, op, value) 三元组，得到 {where!r}")
    if isinstance(where, Iterable):
        items = list(where)
        if not items:
            return None
        return _sequence_node(items, depth)
    raise ValueError(_unsupported_where(where))


def normalize_filter(where: Any) -> Optional[Any]:
    """把任何支持的写法归一成过滤表达式节点（7.43，幂等；空条件 → `None`）。

    接受：`None` / 空序列 / 空迭代器（→ `None`）、`MetricWhere` / `MetricNot` / `MetricAll` / `MetricAny`
    节点（原样返回）、映射 `{"metric","op","value"}`、映射 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}`、
    三元组 `(metric, op, value)`，以及以上元素的任意可迭代序列（序列 = 隐式 AND：单元素返回该元素本身，
    多元素包成 `MetricAll`）。规范化：同类型 `MetricAll` / `MetricAny` 嵌套展平、双重 `MetricNot` 消去；
    原始写法的逻辑嵌套层数超过 `FILTER_MAX_DEPTH`（32）报 `指标条件嵌套超过最大深度 32`。
    报错文案与 `normalize_where` 对平铺条件逐字一致（字符串 / bytes 单值 → `指标条件 ... 不支持（...）`；
    长度不对且不含条件项的元组 / 列表 → `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`；
    映射既不含逻辑键又不恰好是 metric / op / value → `指标条件映射需要且只包含 metric / op / value 三个键，得到 [...]`）。

    7.45 起还接受五个语法糖节点（`MetricBetween` / `MetricContains` / `MetricStartswith` / `MetricEndswith` /
    `MetricRegex`）原样返回（幂等），以及 `op` ∈ `FILTER_SUGAR_OPS` 的三元组 `(metric, op, value)` 与映射
    `{"metric", "op", "value"}`（构造对应语法糖节点，`between` 的 value 为 `(下界, 上界)` 二元组）；
    语法糖节点可放进 `all` / `any` / `not` 与序列（隐式 AND）任意嵌套。

    7.47 起还接受 `MetricCompare` 节点（原样返回，幂等），可放进 `all` / `any` / `not` 与序列任意嵌套；直接传
    `MetricBinary`（或把它放进 `all` / `any` / 序列）报
    `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.48 起 `MetricCall` 同样不能直接当条件（或放进 `all` / `any` / 序列），报
    `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`。
    """
    return _normalize_filter(where, 0)


def check_filter_expr(where: Any) -> Any:
    """`filter_grid` 的 `where` 入口校验（7.43，六个 what-if / 代价-收益结果类共用）。

    `normalize_filter(where)` 归一后为 `None`（`None` / `[]` / `()` / `set()` / 空迭代器）→
    `ValueError("filter_grid 至少需要一个指标条件（where）")`；否则返回归一后的表达式节点
    （`MetricWhere` / `MetricNot` / `MetricAll` / `MetricAny`，7.45 起含五个语法糖节点，7.47 起含 `MetricCompare`）；
    直接传 `MetricBinary` / `MetricCall` 报 `算术节点 ... 不能直接作为过滤条件，请用 MetricCompare 比较`。
    """
    expr = normalize_filter(where)
    if expr is None:
        raise ValueError(FILTER_GRID_NO_CONDITIONS)
    return expr


def _describe_operand(node: Any) -> str:
    text = _describe_node(node)
    if isinstance(node, (MetricWhere, MetricCompare)) or _is_sugar_node(node):
        return text
    return f"({text})"


def _describe_node(node: Any) -> str:
    if isinstance(node, MetricWhere):
        return f"{node.metric} {node.op} {node.value!r}"
    if isinstance(node, MetricCompare):
        return f"{_describe_arith(node.left)} {node.op} {_describe_arith(node.right)}"
    if isinstance(node, MetricBetween):
        return f"{node.metric} between [{node.low!r}, {node.high!r}]"
    if isinstance(node, MetricContains):
        return f"{node.metric} contains {node.text!r}"
    if isinstance(node, MetricStartswith):
        return f"{node.metric} startswith {node.text!r}"
    if isinstance(node, MetricEndswith):
        return f"{node.metric} endswith {node.text!r}"
    if isinstance(node, MetricRegex):
        return f"{node.metric} regex {node.pattern!r}"
    if isinstance(node, MetricNot):
        return f"非({_describe_node(node.child)})"
    if isinstance(node, MetricAll):
        return " 且 ".join(_describe_operand(child) for child in node.children)
    if isinstance(node, MetricAny):
        return " 或 ".join(_describe_operand(child) for child in node.children)
    raise ValueError(_unsupported_where(node))


def describe_filter(node: Any) -> str:
    """把过滤表达式格式化成报错文案（7.43）。

    - `None` / 空序列 → `（空）`；叶子 `m op v`（`repr` 阈值，与 `describe_where` 一致）；
    - `MetricAll` 用 ` 且 ` 连接、`MetricAny` 用 ` 或 ` 连接，孩子是复合节点（`MetricNot` / `MetricAll` /
      `MetricAny`）时加圆括号；`MetricNot` → `非(...)`；
    - 入参先经 `normalize_filter` 归一（映射 / 序列写法与节点写法输出一致；双重取反消去后再格式化）；
    - 7.45 语法糖节点：`m between [lo, hi]`（`None` 边界输出 `None`）/ `m contains 'x'` / `m startswith 'x'` /
      `m endswith 'x'` / `m regex '^x'`，与 `MetricWhere` 一样按叶子处理（在 `all` / `any` 里不加圆括号）；
    - 7.47 `MetricCompare`：`_describe_arith(左) op _describe_arith(右)`（指标名原样、数值 `repr`、`MetricBinary`
      写成 `(左 op 右)`，如 `(kills + backpressure_steps) > 9`），与 `MetricWhere` 一样按叶子处理；
    - 7.48 `MetricCall`：`_describe_arith` 写成 `名(参1, 参2, ...)`（实参里的算术子式保留自己的括号，如
      `abs((kills - 1))`、`clamp((kills + steps), 0, 10)`、`max(min(a, b), abs(c))`）；
    - 平铺条件（叶子或叶子组成的 `MetricAll`）的输出与 `describe_where` 逐字符一致。
    """
    expr = normalize_filter(node)
    if expr is None:
        return "（空）"
    return _describe_node(expr)


def _eval_node(node: Any, point: Any, metric_getter: Callable[[Any, str], Any]) -> bool:
    if isinstance(node, MetricWhere):
        return metric_matches(metric_getter(point, node.metric), node)
    if _is_sugar_node(node):
        return sugar_matches(metric_getter(point, node.metric), node)
    if isinstance(node, MetricCompare):
        return _compare_matches(node, point, metric_getter)
    if isinstance(node, MetricNot):
        return not _eval_node(node.child, point, metric_getter)
    if isinstance(node, MetricAll):
        for child in node.children:
            if not _eval_node(child, point, metric_getter):
                return False
        return True
    if isinstance(node, MetricAny):
        for child in node.children:
            if _eval_node(child, point, metric_getter):
                return True
        return False
    raise ValueError(_unsupported_where(node))


def filter_by_metrics(
    points: Iterable[Any],
    where: Any,
    *,
    metric_getter: Callable[[Any, str], Any],
) -> Tuple[Any, ...]:
    """按指标条件 / 布尔表达式过滤点序列（7.41；7.43 支持 all / any / not 嵌套组合）。

    `points` 任意可迭代对象（点 / 行的顺序即结果顺序，对象直接复用）；`where` 经 `normalize_filter` 统一
    （`None` / 空序列 → 全部保留且不求值）；`metric_getter(point, metric)` 返回该点的指标取值（未知指标由它
    自己抛错，文案与 `values()` 一致）。求值短路：`MetricAll` 遇到假、`MetricAny` 遇到真、叶子失败后都不再
    求值后续分支的指标。返回元组；不改入参。
    """
    expr = normalize_filter(where)
    if expr is None:
        return tuple(points)
    kept: List[Any] = []
    for point in points:
        if _eval_node(expr, point, metric_getter):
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
