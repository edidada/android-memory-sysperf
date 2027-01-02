"""what-if 查询层公共实现（`lmkd_whatif.py` / `memcg_whatif.py` 共用）。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md` 第 7.15 节。

两个 what-if 模块各自负责轴解析、参数替换与网格回放（内核不同：`MemorySimulator` vs `MemcgSimulator`），
但「把网格点集当表来查」的算法完全同构：`find / values / best / marginal / pivot / pivot3 / pivot_n /
pareto / score / rows`。本模块把这些查询抽成不依赖具体 Point 类型的纯函数，调用方只提供：

- `axis_names`（规范轴名有序元组）、`axis_values`（轴 → 有序取值元组）、`points`（每个点有 `.params` 与 `.summary`）；
- `canonicalize(axis_name) -> str`：把用户写的轴名归一成规范名并校验（各模块的 `canonical_axis_name`）；
- `metric_value(point, metric) -> Any`：读指标（各模块的 `metric_value`）。

口径（两个 what-if 模块逐字一致）：

- `find_point`：按部分轴查唯一非空匹配点（未知轴 `ValueError`、无匹配 `KeyError`、多匹配 `ValueError`）；
- `values` / `rows`：按 `points` 顺序取指标 / 展开表格行（`params` + 指定指标）；
- `best_point`：按数值指标取最小 / 最大（并列取先出现；指标为 None 或非数值 → `ValueError`）；
- `marginal`：单轴主效应（该轴每个取值下指标的算术均值，在其余所有轴取值上平均）；
- `pivot` / `pivot3` / `pivot_n`：二轴 / 三轴 / 通用 N 轴交叉表——键是所选轴取值的 `itertools.product`
  （按 `axis_values` 顺序），每格是该轴组合下指标的算术均值（未选中的轴取均值），空格子填 0.0；
  `pivot_n` 接受 1 个轴（等价 `marginal`）到与网格轴数相同的任意个不重复轴；
- `pareto`：多指标帕累托前沿（默认越小越好，`maximize` 里的指标越大越好；`a` 支配 `b` ⇔ 全部指标不差于 `b`
  且至少一项严格更优；指标向量完全相同的点只留网格里最先出现的）；
- `score`：多指标 min–max 归一化加权评分（默认越小越好、`maximize` 越大越好、`max == min` → 0.0，
  `score = round(Σ weight × norm, 6)`，按 score 升序稳定排序，返回 `[(point, score), ...]`）；
- `rank_points` / `top_points`（7.44，闭合 7.43 报告遗留「`filter_grid` 无排序 Top-N」）：按单个数值指标稳定排序
  （默认越小越好、`maximize=True` 越大越好、取值并列保持原顺序，返回 `[(point, float(指标值)), ...]`）与取前 `n` 名
  （`n` 为 `>= 1` 的整数、`n` 大于点数时返回全部点的全排序）；`metric` 非空字符串 / `maximize` 必须 bool /
  指标为 `None` 或 `NaN` / 非数值各有明确 `ValueError`，校验口径与 `best_point` / `numeric_metric` 对齐；
  六个 what-if / 代价-收益结果类的 `top_grid(metric, n, *, maximize=False)` 一行委托本模块。
- `check_rank_metrics` / `rank_points_multi` / `top_points_multi` / `top_points_by_group`（7.46，闭合 7.45 报告遗留
  「`top_grid` 单指标无多指标字典序 / 分组 Top-N」）：多指标字典序稳定排序（默认全部越小越好、`maximize` 里的指标
  越大越好，`metrics` 必须是非空且不重复的指标名序列、`maximize` 可给单个指标名或序列；取值 `None` / `NaN` / 非数值
  文案与 `rank_points` 逐字一致；返回 `[(point, (指标值, ...)), ...]`，指标值按 `metrics` 顺序且不取负号）与按轴分组
  每组内 Top-N（`group_by` 规则同 `pivot_n`：非空轴名序列、经 `require_axis` 归一且不重复；组序按 `group_by` 轴顺序对
  `axis_values` 做 `itertools.product`、没有点的组跳过、组内 `rank_points` 稳定取前 `n`，返回扁平 `[(point, 指标值), ...]`）；
  六个 what-if / 代价-收益结果类的 `top_grid_multi(metrics, n, *, maximize=())` 与
  `top_grid_by(group_by, metric, n, *, maximize=False)` 一行委托本模块。
- 排序键表达式（7.65，闭合 7.64 报告 §6 遗留第 1 条后半「分组 / 嵌套聚合结果作 `top_grid*` 排序键」与第 8 条前半）：`rank_points` /
  `top_points` 的 `metric`、`check_rank_metrics` / `rank_points_multi` / `top_points_multi` 的 `metrics` 与 `maximize`、
  `top_points_by_group` 的 `metric` 除指标名字符串外还接受「排序键表达式节点」——`memcg_global_filter` 的十类节点
  `MetricBinary` / `MetricCall` / `MetricNeg` 与 `MetricAggregate` / `MetricQuantile` / `MetricWeighted` /
  `MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`（可任意嵌套：
  `avg_by(g, kills) - kills`、`quantile(avg_by(g, kills), 50)`、`avg(avg_by((g, h), kills))`、`max(kills, 1)`、`-kills`）。
  节点先经 `normalize_sort_key`（= `fold_constants`）归一：折成指标名 `str`（`kills + 0`）走指标名口径、折成数值常量 `float`
  （`kills - kills` → `0.0`、`abs(-3)` → `3.0`）逐点同值稳定保序、其余按折叠后节点经 `sort_key_values` 求整列
  （聚合 / 分组 / 嵌套聚合基准是**整个候选点集**；`top_points_by_group` 的候选点集是**每个组自己的点集**）；排序仍默认越小越好、
  `maximize` 里的键越大越好；指标名 / 节点混排、重复检测、`maximize` 成员检查都按归一后的键比较；
  旧报错文案（`metric 必须是非空字符串，得到 ...`、`metrics 里的每个指标名必须是非空字符串，得到 ...`、`指标 '...' 在该点为 None...`）
  逐字不变，表达式键在文案里的主语是归一后的指标名或 `describe_sort_key` 文本（`avg_by(g, kills)`、`(kills - avg_by(g, kills))`、`0.0`）；
  `rank_points` / `top_points` / `rank_points_multi` / `top_points_multi` / `top_points_by_group` 新增末尾可选参数 `axis_getter`（默认 `point_axis`，
  报告类把 `(行, 点)` 对当点传时包一层 `lambda pair, axis: point_axis(pair[1], axis)`）。

所有函数只读 `point.params` 与 `metric_value(point, name)`，不要求具体 dataclass 类型：
`lmkd_whatif.WhatIfResult` 与 `memcg_whatif.MemcgWhatIfResult` 的同名方法都是一行委托到本模块，
两边行为与报错文案由同一份实现保证一致。
- 最优性查询三入口（7.66，闭合 7.65 报告 §6 遗留第 2 条前半）：`best_point` 的 `metric`、`pareto` 的 `metrics` 与 `maximize`、`score` 的
  `weights` 键与 `maximize` 除指标名字符串外还接受 7.65 的十类排序键表达式节点（三个函数各新增末尾可选参数 `axis_getter`，默认
  `point_axis`；报告类的 `(行, 点)` 对由调用方包一层 `lambda pair, axis: point_axis(pair[1], axis)`）：节点先经 `_normalize_rank_key`
  归一（折成指标名 → 指标名口径、折成数值常量 → `float` 常量列、其余折叠后节点经 `sort_key_values` 在整个 `points` 上求一条
  `float` 列，见 `_metric_column`）；`pareto` / `score` 的 `maximize` 可直接传单个节点（`_maximize_key_set`），多余项文案
  `maximize 含有不在 metrics 中的指标: ...` / `... weights ...` 用 `describe_sort_key` 文本（`_maximize_extra_error`）；`score` 的
  `weights` 键可为 frozen 节点，归一后重复报 `weights 含有重复指标 ...`；`metrics` / `weights` 全是指标名（含折叠成指标名的节点）时走
  旧路径，旧文案逐字不变。

查询展示侧六入口（7.67，闭合 7.66 报告 §6 遗留第 1 条前半的展示侧与第 3 条）：`values` 的 `metric`、`marginal` / `pivot` / `pivot3` /
`pivot_n` 的 `metric`、`rows` 的 `metrics` 每项除指标名字符串外还接受 7.65 的十类排序键表达式节点（六个函数各新增末尾可选参数
`axis_getter`，默认 `point_axis`）；节点先经 `_normalize_rank_key` 归一 —— 折成指标名 → 指标名口径（`values` / `rows` 取
`metric_value` 原始值；`marginal` / `pivot*` 逐点 `numeric_metric`），折成数值常量 → 逐点同值列，其余折叠后节点经 `sort_key_values`
在整个 `points` 上求一条 `float` 列（见 `_metric_column`）；`rows` 里节点列的名字是指标名（折成指标名时，与指标名列同键同值）或
`describe_sort_key` 文本（`avg_by(g, kills)`、`(kills - avg_by(g, kills))`、`0.0`）；`rows` 的 `metrics` 全为非节点（指标名 / 非法值）
时走旧行循环、文案逐字不变，含节点时逐列先取整列再拼行；指标名字符串与非节点的非法值逐字沿用旧口径（`未知指标 ...`、
`指标 '...' 不是数值: ...`、轴校验顺序不变）。

排序键求值 CSE（7.69，闭合 7.68 报告 §6 遗留第 2 条前半「排序键跨列 CSE」）：多列入口 `rows`（含节点时）/ `pareto`（非全指标名分支）/
`score`（非全指标名分支）的节点列共用一个 `memcg_global_filter.SortKeyContext`（`_metric_column` 新增末尾可选参数 `context`，节点列改走
`context.values(key)`）：跨列共享聚合表（同一聚合节点 `avg_by(g, kills)` 只在整个 `points` 上算一次）、按归一后的键缓存整列（重复列 /
折叠等价节点只算第一遍并返回同一元组对象）；指标名与数值常量分支不看 `context`，旧文案与取值口径逐字不变（`str` 列仍是逐点
`metric_getter` 原值，`float` 列仍是同值列）；单列入口 `values / marginal / pivot*` 与 `rank_points* / top_points* / best_point` 不变。
跨调用复用由调用方持有同一个 `SortKeyContext`（或直接 `sort_key_columns`）完成，结果类方法保持无状态、不跨调用持有缓存。
"""
from __future__ import annotations

import itertools
import math
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .memcg_global_filter import (
    SortKeyContext,
    describe_sort_key,
    is_sort_key_node,
    normalize_sort_key,
    sort_key_values,
)

Canonicalizer = Callable[[str], str]
MetricGetter = Callable[[Any, str], Any]


def numeric_metric(value: Any, metric: str) -> float:
    """把指标值转成 float；bool、字符串、None、list 等非数值 → `ValueError`。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"指标 {metric!r} 不是数值: {value!r}")
    return float(value)


def format_params(params: Mapping[str, Any]) -> str:
    """把参数组合格式化成 `{轴=值, ...}`（用于 `参数组合 {...} 非法` 报错）。"""
    return "{" + ", ".join(f"{k}={v!r}" for k, v in params.items()) + "}"


def require_axis(
    axis_names: Sequence[str], axis: str, *, canonicalize: Canonicalizer
) -> str:
    """把用户写的轴名归一成规范名，并校验它属于本网格的轴；否则 `ValueError("未知轴 ...")`。"""
    canon = canonicalize(axis)
    if canon not in axis_names:
        raise ValueError(
            f"未知轴 {axis!r}（本网格的轴: {', '.join(axis_names)}）"
        )
    return canon


def find_point(
    points: Sequence[Any],
    axis_names: Sequence[str],
    params: Mapping[str, Any],
    *,
    canonicalize: Canonicalizer,
) -> Any:
    """按参数查唯一的点（可只给部分轴；轴名先经 `canonicalize` 归一）。

    - 给了不属于本网格的轴 → `ValueError`；
    - 没有点匹配 → `KeyError`；
    - 匹配到多个点（部分匹配不唯一）→ `ValueError`，提示补全剩余轴。
    """
    canon = {canonicalize(k): v for k, v in params.items()}
    for name in canon:
        if name not in axis_names:
            raise ValueError(
                f"未知轴 {name!r}（本网格的轴: {', '.join(axis_names)}）"
            )
    matched = [
        p for p in points if all(p.params.get(n) == v for n, v in canon.items())
    ]
    if not matched:
        raise KeyError(f"没有参数组合 {canon} 对应的点")
    if len(matched) > 1:
        rest = [n for n in axis_names if n not in canon]
        raise ValueError(
            f"参数 {canon} 匹配到 {len(matched)} 个点，请补全其余轴: {', '.join(rest)}"
        )
    return matched[0]


def values(
    points: Sequence[Any],
    metric: Any,
    *,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Any]:
    """按 `points` 顺序列出各点的指标值（见调用方的 `metric_value`）。

    7.67：`metric` 还可传排序键表达式节点（十类，可任意嵌套，如 `avg_by(g, kills)`、`kills - avg_by(g, kills)`、`kills * 0`）：
    节点先经 `_normalize_rank_key` 归一后由 `_metric_column` 取整列 —— 折成指标名（`kills + 0` → `"kills"`）走指标名口径逐点
    `metric_value` 返回**原始值**（与 `values("kills")` 逐元素相同）、折成数值常量（`kills - kills` → `0.0`）每点同值，其余节点经
    `sort_key_values` 在**整个 `points`** 上求一条 `float` 列（`axis_getter` 透传，默认 `point_axis`；逐点 `None` 按算术表达式文案
    报 `指标 'kills' 在该点为 None，不能用于算术表达式`，裸聚合空点集按 `sort_key_values` 文案报「没有任何数值」）。指标名字符串与
    任何非节点的非法值（如 `123`、`None`、过滤器节点）逐字沿用旧口径：直接 `metric_value(p, metric)`（`未知指标 ...`）；`points`
    为空时节点路径按 `sort_key_values` 边界返回 `[]`（裸聚合 `avg(kills)` 除外）。
    """
    if isinstance(metric, str) or not is_sort_key_node(metric):
        return [metric_value(p, metric) for p in points]
    return _metric_column(
        list(points),
        _normalize_rank_key(metric),
        metric_getter=metric_value,
        axis_getter=axis_getter,
    )


def best_point(
    points: Sequence[Any],
    metric: Any,
    *,
    minimize: bool = True,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Any:
    """按数值指标 / 排序键表达式找最优（最小 / 最大）的点；指标为 None 或非数值时 `ValueError`（并列取先出现的点）。

    7.66：`metric` 还可传排序键表达式节点（`memcg_global_filter.is_sort_key_node` 的十类节点：`MetricBinary` / `MetricCall` /
    `MetricNeg` 与七类聚合节点，可任意嵌套，如 `avg_by(g, kills)`、`quantile(avg_by(g, kills), 50)`、`kills - avg_by(g, kills)`）：
    节点先经 `_normalize_rank_key` 归一 —— 折成指标名（`kills + 0`）走指标名口径（`_metric_column` 逐点 `metric_value`）、折成数值
    常量（`kills - kills` → `0.0`）每点同值（并列取先出现的点，即第一个点）、其余节点经 `sort_key_values` 在**整个 `points`** 上
    求一条 `float` 列（`axis_getter` 透传，默认 `point_axis`；逐点 `None` 按算术表达式文案报 `指标 'kills' 在该点为 None，不能用于
    算术表达式`，聚合空数值集按 `sort_key_values` 文案抛）；表达式键的 `None` / 非数值文案主语是归一后的指标名或 `describe_sort_key`
    文本；表达式路径 `points` 为空先报 `points 不能为空`。指标名字符串（与任何非节点的非法值）逐字沿用旧口径（循环内逐点
    `metric_value` → `None` 报 `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较` → `numeric_metric`，`points`
    为空在循环后报 `points 不能为空`）；并列取先出现、稳定比较方向不变。
    """
    if isinstance(metric, str) or not is_sort_key_node(metric):
        best: Optional[Any] = None
        best_val: Optional[float] = None
        for p in points:
            v = metric_value(p, metric)
            if v is None:
                raise ValueError(
                    f"指标 {metric!r} 在该点为 None（如无 kill 时 first_kill_step），无法比较"
                )
            num = numeric_metric(v, metric)
            if best_val is None or (num < best_val if minimize else num > best_val):
                best_val = num
                best = p
        if best is None:
            raise ValueError("points 不能为空")
        return best
    items = list(points)
    if not items:
        raise ValueError("points 不能为空")
    key = _normalize_rank_key(metric)
    label = _key_label(key)
    column = _metric_column(
        items, key, metric_getter=metric_value, axis_getter=axis_getter
    )
    best = None
    best_val = None
    for p, raw in zip(items, column):
        if raw is None:
            raise ValueError(
                f"指标 {label!r} 在该点为 None（如无 kill 时 first_kill_step），无法比较"
            )
        num = numeric_metric(raw, label)
        if best_val is None or (num < best_val if minimize else num > best_val):
            best_val = num
            best = p
    return best


def _metric_column(
    items: Sequence[Any],
    key: Any,
    *,
    metric_getter: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
    context: Optional[SortKeyContext] = None,
) -> List[Any]:
    """7.66：对一个已归一的查询键（`str` 指标名 / `float` 常量 / 排序键节点）在 `items` 上取整列原始值（与 `items` 等长同序）。

    - `str` 指标名 → 逐点 `metric_getter(point, 名称)`（原始值，`None` / 非数值由调用方按各自文案报错，与旧口径一致）；
    - 数值常量（`float`，节点折成常量如 `kills - kills` → `0.0`）→ `[key] * len(items)`；
    - 其它（已归一的排序键表达式节点）→ `sort_key_values(items, key, metric_getter=metric_getter, axis_getter=axis_getter)` 转 `list`
      （聚合 / 分组 / 嵌套聚合在整个 `items` 上求一次；逐点 `None` / 非数值 / `NaN` 按算术表达式文案报错）；
    - 7.69：新增末尾可选参数 `context`（`SortKeyContext`）—— 节点列改走 `context.values(key)` 转 `list`（跨列共享聚合表与整列缓存）；
      `str` / `float` 分支不看 `context`（与旧口径逐字一致）；`context=None` 时仍逐列 `sort_key_values`。
    """
    if isinstance(key, str):
        return [metric_getter(point, key) for point in items]
    if isinstance(key, float):
        return [key] * len(items)
    if context is not None:
        return list(context.values(key))
    return list(
        sort_key_values(items, key, metric_getter=metric_getter, axis_getter=axis_getter)
    )


def _maximize_key_set(maximize: Any) -> "frozenset[Any]":
    """7.66：`pareto` / `score` 的 `maximize` 归一成已归一键的集合（单个排序键节点等价只传一项；其余按可迭代逐项 `_normalize_rank_key`）。

    非可迭代且不是排序键节点的值（如 `None` / `True` / 数值）迭代时报 `TypeError`（与旧口径 `set(maximize)` 一致）；字符串
    `maximize` 不做特殊处理（逐字符迭代，旧行为不变）。
    """
    if is_sort_key_node(maximize):
        return frozenset({_normalize_rank_key(maximize)})
    return frozenset(_normalize_rank_key(item) for item in maximize)


def _maximize_extra_error(extra: Any, noun: str) -> str:
    """7.66：`maximize` 多余项的报错文案（`noun` = `metrics` / `weights`）——先列指标名（按名字排序），再列常量 / 表达式节点（按描述
    排序）取第一个；主语用 `describe_sort_key`（指标名 → `repr`，与旧文案 `'zz'` 逐字一致；常量 / 节点 → 描述文本如 `0.0`、
    `avg_by(g, kills)`）。"""
    ordered = sorted(
        extra,
        key=lambda key: (0, key) if isinstance(key, str) else (1, describe_sort_key(key)),
    )
    return f"maximize 含有不在 {noun} 中的指标: {describe_sort_key(ordered[0])}"


def _is_rank_key(metric: Any) -> bool:
    """7.65：单个排序键是否合法 —— 非空指标名字符串（7.44 起）或 `memcg_global_filter` 的十类排序键表达式节点（7.65 起）。"""
    if isinstance(metric, str):
        return bool(metric)
    return is_sort_key_node(metric)


def _normalize_rank_key(metric: Any) -> Any:
    """7.65：把单个排序键归一成规范值，供多键去重 / `maximize` 成员校验 / 整列求值共用（幂等）。

    - 非空指标名字符串原样返回 `str`；
    - 表达式节点（`is_sort_key_node`）先经 `normalize_sort_key`（常量折叠 + 含指标名代数化简）：折成指标名 `str`
      （`kills + 0` / `min(kills, kills)` → `"kills"`）返回该指标名、折成数值常量（`kills - kills` → `0.0`、`abs(-3)` → `3.0`）
      返回 `float`、其余返回折叠后的节点（`avg_by(g, kills * 1)` → `avg_by(g, kills)`）；
    - 其它（非法键）原样返回，由调用方报旧文案。
    """
    if isinstance(metric, str):
        return metric
    if not is_sort_key_node(metric):
        return metric
    folded = normalize_sort_key(metric)
    if isinstance(folded, str):
        return folded
    if isinstance(folded, (int, float)) and not isinstance(folded, bool):
        return float(folded)
    return folded


def _key_label(key: Any) -> str:
    """7.65：排序键在报错文案里的名字（`_metric_float` 会再套 `!r`）—— 指标名字符串原样（得到 `'kills'`，与 7.44 逐字一致）；
    数值常量 / 表达式节点用 `describe_sort_key` 文本（`0.0`、`avg_by(g, kills)`、`(kills - avg_by(g, kills))`）。"""
    if isinstance(key, str):
        return key
    return describe_sort_key(key)


def _check_rank_args(metric: Any, maximize: Any) -> None:
    """7.44 / 7.65：`rank_points` / `top_points` 的公共入参校验（`metric` 是非空字符串或排序键表达式节点 → `maximize` 必须是 bool）。

    文案沿用 7.44 逐字不改：`metric 必须是非空字符串，得到 ...`（空字符串 / `None` / 数值 / 过滤节点都算非法）。
    """
    if not _is_rank_key(metric):
        raise ValueError(f"metric 必须是非空字符串，得到 {metric!r}")
    if not isinstance(maximize, bool):
        raise ValueError(f"maximize 必须是 bool，得到 {maximize!r}")


def check_top_n(n: Any) -> int:
    """校验排序取前 N 的名次 `n`（7.44）：必须是 `>= 1` 的 `int`（`bool` 不算），否则
    `ValueError("n 必须是 >= 1 的整数，得到 ...")`；合法时原样返回 `n`。"""
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError(f"n 必须是 >= 1 的整数，得到 {n!r}")
    return n


def rank_points(
    points: Sequence[Any],
    metric: Any,
    *,
    maximize: bool = False,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Tuple[Any, float]]:
    """按单个数值指标 / 排序键表达式对点 / 行做全排序（7.44；7.65 起 `metric` 还可为排序键表达式节点），
    返回 `[(point, 指标值), ...]`（指标值已转 float）。

    - `metric` 必须是非空字符串或排序键表达式节点（`memcg_global_filter.is_sort_key_node` 十类：`MetricBinary` / `MetricCall` /
      `MetricNeg` 与七类聚合节点，可任意嵌套），否则 `ValueError("metric 必须是非空字符串，得到 ...")`（文案沿用 7.44 不改）；
      `maximize` 必须是 bool（否则 `ValueError("maximize 必须是 bool，得到 ...")`）；
    - 7.65 排序键三种口径（`_normalize_rank_key`）：指标名字符串 → 逐点 `metric_value(point, 名称)`（7.44 旧口径）；表达式节点折成
      指标名（如 `kills + 0`）→ 同指标名口径；折成数值常量（如 `kills - kills` → `0.0`）→ 每点同值、稳定排序保持 `points` 原顺序；
      其余表达式 / 聚合节点 → 循环前先在整个 `points` 上调 `sort_key_values` 求整列（聚合 / 分组 / 嵌套聚合基准是整个 `points`，
      报错先抛，与 `compute_aggregates` 同口径），再逐点 `_metric_float`；
    - 默认 `maximize=False` 越小越好（与 `best_point(minimize=True)` / `pareto` / `score` 同一默认方向），
      `maximize=True` 越大越好；
    - 指标取值与 `values()` 同口径（调用方的 `metric_value`）：某点为 `None` 报
      `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与 `best_point` 逐字一致；表达式键的文案主语是
      归一后的指标名或 `describe_sort_key` 文本）；非数值（bool / str / list 等）报 `指标 '...' 不是数值: ...`
      （`numeric_metric`）；`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`；
    - `axis_getter`（7.65）：表达式键里分组节点读轴取值用的 `(point, axis) -> 键` 函数，默认 `memcg_global_filter.point_axis`
      （读 `point.params[axis]`）；报告类把 `(行, 点)` 对当点传时由调用方包一层 `lambda pair, axis: point_axis(pair[1], axis)`；
    - 稳定排序：取值并列时保持 `points` 里的先后顺序；点 / 行对象直接复用，不改入参；`points` 为空报
      `ValueError("points 不能为空")`（在 `metric` / `maximize` 校验之后、逐点求值之前）。
    """
    _check_rank_args(metric, maximize)
    items = list(points)
    if not items:
        raise ValueError("points 不能为空")
    key = _normalize_rank_key(metric)
    label = _key_label(key)
    column: Optional[Tuple[float, ...]] = None
    if not isinstance(key, (str, float)):
        column = sort_key_values(items, key, metric_getter=metric_value, axis_getter=axis_getter)
    scored: List[Tuple[int, Any, float]] = []
    for index, point in enumerate(items):
        if column is not None:
            raw: Any = column[index]
        elif isinstance(key, float):
            raw = key
        else:
            raw = metric_value(point, key)
        num = _metric_float(raw, label)
        scored.append((index, point, num))
    scored.sort(key=lambda item: (-item[2] if maximize else item[2], item[0]))
    return [(point, num) for _index, point, num in scored]


def top_points(
    points: Sequence[Any],
    metric: Any,
    n: int,
    *,
    maximize: bool = False,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Tuple[Any, float]]:
    """按单个数值指标 / 排序键表达式取前 `n` 名（7.44；7.65 起 `metric` 还可为排序键表达式节点），返回 `[(point, 指标值), ...]`
    （长度 `min(n, 点数)`）。

    校验顺序：`metric` 非空字符串或排序键表达式节点 → `maximize` 必须是 bool → `n` 是 `>= 1` 的 int（`check_top_n`，`bool` 不算）→
    `points` 不能为空；排序与报错口径同 `rank_points`（并列保持原顺序、`None` / 非数值 / `NaN` / 未知指标 / 聚合空数值集原样抛）。
    `n` 大于点数时返回全部点的全排序（不报错）；点 / 行对象直接复用，不改入参；`axis_getter` 透传 `rank_points`。
    """
    _check_rank_args(metric, maximize)
    check_top_n(n)
    return rank_points(
        points, metric, maximize=maximize, metric_value=metric_value, axis_getter=axis_getter
    )[:n]


def _name_sequence(value: Any, label: str, noun: str) -> List[Any]:
    """7.46：把 `metrics` / `group_by` 这类「名字序列」入参规范成 list（单个字符串 / bytes / 映射 / 非可迭代报错）。"""
    if isinstance(value, str):
        raise ValueError(
            f"{label} 必须是{noun}序列（如 [{value!r}]），不能只传一个字符串 {value!r}"
        )
    if isinstance(value, (bytes, bytearray, Mapping)):
        raise ValueError(f"{label} 必须是{noun}序列，得到 {value!r}")
    try:
        return list(value)
    except TypeError:
        raise ValueError(f"{label} 必须是{noun}序列，得到 {value!r}") from None


def check_rank_metrics(metrics: Any) -> Tuple[Any, ...]:
    """校验多指标排序（7.46；7.65 起每项还可为排序键表达式节点）的 `metrics`：非空、每项合法、归一后不重复；返回归一后的 `tuple`。

    - 每项合法 = 非空字符串或 `memcg_global_filter.is_sort_key_node` 的十类排序键表达式节点；返回的每项经 `_normalize_rank_key`
      归一（字符串原样；节点折成指标名 `str` / 数值常量 `float` / 折叠后的节点）；
    - 单个字符串（如 `"kills"`）报 `metrics 必须是指标名序列（如 ['kills']），不能只传一个字符串 'kills'`；
      bytes / 映射 / 非可迭代对象报 `metrics 必须是指标名序列，得到 ...`；
    - 空序列报 `metrics 不能为空`；某项既不是非空字符串也不是排序键节点报 `metrics 里的每个指标名必须是非空字符串，得到 ...`
      （文案沿用 7.46 不改）；
    - 重复指标按归一后的键比较（`["kills", "kills"]`、`[kills + 0, "kills"]`、`[avg_by(g, kills), avg_by(g, kills * 1)]` 都算重复；
      折成常量的节点与同值 `float` 也算重复）报 `metrics 不能有重复指标 'kills'` / `metrics 不能有重复指标 avg_by(g, kills)` /
      `metrics 不能有重复指标 0.0`（`describe_sort_key` 文本；指标名字符串仍是 `repr`）。
    """
    items = _name_sequence(metrics, "metrics", "指标名")
    if not items:
        raise ValueError("metrics 不能为空")
    names: List[Any] = []
    for item in items:
        if not _is_rank_key(item):
            raise ValueError(f"metrics 里的每个指标名必须是非空字符串，得到 {item!r}")
        key = _normalize_rank_key(item)
        if key in names:
            raise ValueError(f"metrics 不能有重复指标 {describe_sort_key(key)}")
        names.append(key)
    return tuple(names)


def _maximize_names(maximize: Any, names: Sequence[Any]) -> "frozenset[Any]":
    """校验多指标排序（7.46；7.65 起每项还可为排序键表达式节点）的 `maximize`：单个指标名 / 节点或它们的序列（默认 `()` = 全部越小越好）。

    - 单个字符串（如 `"kills"`）或单个排序键表达式节点（如 `avg_by(g, kills)`）等价于只传一项的序列；bytes / 映射 / 非可迭代
      （含 `True`、`None`）报 `maximize 必须是指标名序列或单个指标名，得到 ...`；
    - 每项合法 = 非空字符串或排序键表达式节点，否则 `maximize 里的每个指标名必须是非空字符串，得到 ...`（文案沿用 7.46 不改）；
      节点经 `_normalize_rank_key` 归一（与 `check_rank_metrics` 同口径：`maximize=[kills + 0]` 等价于 `maximize=["kills"]`）；
    - 含不在 `metrics`（已归一）里的键报 `maximize 含有不在 metrics 中的指标: 'x'` / `...: avg_by(g, kills)` / `...: 0.0`
      （`describe_sort_key` 文本；多个多余项先列指标名（按名字排序）、再列常量 / 表达式节点（按描述排序）取第一个）；
    - 返回归一后的 `frozenset`（成员与 `check_rank_metrics` 返回值同口径，可直接做 `in` 判断）。
    """
    if isinstance(maximize, str):
        raw: List[Any] = [maximize]
    elif is_sort_key_node(maximize):
        raw = [maximize]
    elif isinstance(maximize, (bytes, bytearray, Mapping)):
        raise ValueError(f"maximize 必须是指标名序列或单个指标名，得到 {maximize!r}")
    else:
        try:
            raw = list(maximize)
        except TypeError:
            raise ValueError(
                f"maximize 必须是指标名序列或单个指标名，得到 {maximize!r}"
            ) from None
    normalized: List[Any] = []
    for item in raw:
        if not _is_rank_key(item):
            raise ValueError(f"maximize 里的每个指标名必须是非空字符串，得到 {item!r}")
        normalized.append(_normalize_rank_key(item))
    max_set = set(normalized)
    extra = max_set - set(names)
    if extra:
        ordered = sorted(
            extra,
            key=lambda key: (0, key) if isinstance(key, str) else (1, describe_sort_key(key)),
        )
        raise ValueError(f"maximize 含有不在 metrics 中的指标: {describe_sort_key(ordered[0])}")
    return frozenset(max_set)


def _metric_float(value: Any, metric: str) -> float:
    """多指标排序（7.46）的单值口径：`None` / 非数值 / `NaN` 与 `rank_points` 逐字一致。"""
    if value is None:
        raise ValueError(
            f"指标 {metric!r} 在该点为 None（如无 kill 时 first_kill_step），无法比较"
        )
    num = numeric_metric(value, metric)
    if math.isnan(num):
        raise ValueError(f"指标 {metric!r} 在该点为 NaN，无法排序")
    return num


def _rank_multi(
    items: Sequence[Any],
    names: Sequence[Any],
    max_set: "frozenset[Any]",
    *,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Tuple[Any, Tuple[float, ...]]]:
    """多指标字典序稳定排序内核（7.46；7.65 抽出，`rank_points_multi` / `top_points_multi` 共用）：`names` 已归一、`max_set` 已校验、`items` 非空。

    `names` 每项三种口径（与 `rank_points` 同）：`str` 指标名 → 逐点 `metric_value`；`float` 常量（节点折成常量）→ 每点同值；
    表达式节点 → 循环前先对整个 `items` 调 `sort_key_values` 求整列（聚合 / 分组 / 嵌套聚合基准是整个 `items`；同一节点只求一次、
    不同键各自求值、无 CSE）。逐点按 `metrics` 顺序求值（`None` / 非数值 / `NaN` 先在靠左的键上报，文案主语是归一后的指标名或
    `describe_sort_key` 文本）；`maximize` 里的列在排序键里取负号；指标向量完全并列时保持 `items` 原有先后。
    """
    labels = [_key_label(name) for name in names]
    columns: Dict[int, Tuple[float, ...]] = {}
    for position, name in enumerate(names):
        if not isinstance(name, (str, float)):
            columns[position] = sort_key_values(
                items, name, metric_getter=metric_value, axis_getter=axis_getter
            )
    scored: List[Tuple[Tuple[float, ...], int, Any, Tuple[float, ...]]] = []
    for index, point in enumerate(items):
        values: List[float] = []
        for position, name in enumerate(names):
            if isinstance(name, float):
                raw: Any = name
            elif isinstance(name, str):
                raw = metric_value(point, name)
            else:
                raw = columns[position][index]
            values.append(_metric_float(raw, labels[position]))
        value_tuple = tuple(values)
        sort_key = tuple(-v if name in max_set else v for name, v in zip(names, value_tuple))
        scored.append((sort_key, index, point, value_tuple))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [(point, value_tuple) for _key, _index, point, value_tuple in scored]


def rank_points_multi(
    points: Sequence[Any],
    metrics: Any,
    *,
    maximize: Any = (),
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Tuple[Any, Tuple[float, ...]]]:
    """按多个数值指标 / 排序键表达式做字典序全排序（7.46；7.65 起 `metrics` 每项还可为排序键表达式节点），
    返回 `[(point, (指标值, ...)), ...]`（指标值按 `metrics` 顺序的 float）。

    - 校验顺序：`metrics`（`check_rank_metrics`：非空、每项非空字符串或排序键节点、归一后不重复）→ `maximize`
      （`_maximize_names`：指标名 / 节点序列或单个，必须都在 `metrics` 里，节点与 `metrics` 同归一口径）→ `points` 不能为空；
      全部是 `ValueError`；
    - 方向：默认所有指标越小越好；列在 `maximize` 里的指标越大越好（与 `pareto` / `score` 同一约定）；
    - 字典序：先比 `metrics[0]`，相等再比 `metrics[1]`，依此类推；整个指标向量完全并列时保持 `points` 原有先后；
    - 取值口径同 `rank_points`：指标名字符串逐点 `metric_value`；表达式节点在循环前整列经 `sort_key_values` 求值
      （`axis_getter` 透传，聚合 / 分组 / 嵌套聚合基准是整个 `points`，报错先于逐点校验）；`None` →
      `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`、非数值 → `numeric_metric`、`NaN` →
      `指标 '...' 在该点为 NaN，无法排序`（表达式键主语为归一后的指标名或 `describe_sort_key` 文本）；
    - 稳定排序、点 / 行对象直接复用、不改入参；返回的指标值元组按 `metrics` 顺序、不取负号（`maximize` 只影响排序方向）。
    """
    names = check_rank_metrics(metrics)
    max_set = _maximize_names(maximize, names)
    items = list(points)
    if not items:
        raise ValueError("points 不能为空")
    return _rank_multi(items, names, max_set, metric_value=metric_value, axis_getter=axis_getter)


def top_points_multi(
    points: Sequence[Any],
    metrics: Any,
    n: int,
    *,
    maximize: Any = (),
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Tuple[Any, Tuple[float, ...]]]:
    """按多个数值指标 / 排序键表达式做字典序取前 `n` 名（7.46；7.65 起 `metrics` 每项还可为排序键表达式节点）。

    校验顺序：`metrics` → `maximize` → `n`（`check_top_n`：`>= 1` 的 int、`bool` 不算）→ `points` 不能为空；
    排序与报错口径同 `rank_points_multi`；`n` 大于点数时返回全部点的全排序（不报错）；不改入参；`axis_getter` 透传。
    """
    names = check_rank_metrics(metrics)
    max_set = _maximize_names(maximize, names)
    check_top_n(n)
    items = list(points)
    if not items:
        raise ValueError("points 不能为空")
    return _rank_multi(items, names, max_set, metric_value=metric_value, axis_getter=axis_getter)[:n]


def top_points_by_group(
    points: Sequence[Any],
    metric: Any,
    n: int,
    group_by: Any,
    *,
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    canonicalize: Canonicalizer,
    maximize: bool = False,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Tuple[Any, float]]:
    """按一个或多个轴分组、每组内按单个数值指标 / 排序键表达式取前 `n` 名（7.46；7.65 起 `metric` 还可为排序键表达式节点），
    返回展平的 `[(point, 指标值), ...]`。

    - 校验顺序：`metric` 非空字符串或排序键表达式节点 → `maximize` 必须是 bool（`_check_rank_args`）→ `n`（`check_top_n`）→
      `group_by` → `points` 不能为空；
    - `group_by` 规则同 `pivot_n`：单个字符串 / bytes / 映射 / 非可迭代报 `group_by 必须是轴名序列（如 [...]），不能
      只传一个字符串 '...'` / `group_by 必须是轴名序列，得到 ...`；空序列报 `group_by 不能为空`；每个轴名必须是非空
      字符串（否则 `group_by 里的每个轴名必须是非空字符串，得到 ...`）；轴名经 `require_axis` 归一且须属于本网格
      （`未知轴 '...'（本网格的轴: ...）` / `无法识别的轴名 ...`）；归一后重复报
      `group_by 需要 N 个不同的轴（'...' 重复）`；
    - 分组与顺序：分组键 = 点在 `group_by` 各轴上的取值元组（读 `point.params[轴名]`）；各组按 `group_by` 轴顺序对
      `axis_values` 做 `itertools.product`（第 1 个轴最外层）依次输出、没有点的组跳过；组内用 `rank_points` 稳定排序取前
      `min(n, 组内点数)` 名（并列保持原顺序），返回展平后的扁平顺序；
    - 7.65 排序键表达式：`metric` 是表达式节点时，聚合 / 分组 / 嵌套聚合在**每个组自己的点集 `group`**（不是整个 `points`）上
      重新求值——分组 Top-N 的语义是「组内按该组自身口径排」：组内只有 1 个点时 `avg_by(g, kills)` 即该点自身 `kills`；
      `axis_getter` 透传 `rank_points` → `sort_key_values`（默认 `point_axis`；报告类传网格点 `self.grid.points`，无需自定义）；
    - 报错口径同 `rank_points`：`None` / 非数值 / `NaN` / 未知指标 / `n` / `maximize` / `metric` 逐字一致；
    - 只读：点 / 行对象直接复用、不改 `points` 与 `axis_values`。
    """
    _check_rank_args(metric, maximize)
    check_top_n(n)
    raw_axes = _name_sequence(group_by, "group_by", "轴名")
    if not raw_axes:
        raise ValueError("group_by 不能为空")
    canon_axes: List[str] = []
    for raw in raw_axes:
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"group_by 里的每个轴名必须是非空字符串，得到 {raw!r}")
        canon = require_axis(axis_names, raw, canonicalize=canonicalize)
        if canon in canon_axes:
            raise ValueError(f"group_by 需要 {len(raw_axes)} 个不同的轴（{raw!r} 重复）")
        canon_axes.append(canon)
    items = list(points)
    if not items:
        raise ValueError("points 不能为空")
    buckets: Dict[Tuple[Any, ...], List[Any]] = {}
    for point in items:
        key = tuple(point.params[c] for c in canon_axes)
        buckets.setdefault(key, []).append(point)
    out: List[Tuple[Any, float]] = []
    for combo in itertools.product(*(axis_values[c] for c in canon_axes)):
        group = buckets.get(combo)
        if not group:
            continue
        ranked = rank_points(
            group,
            metric,
            maximize=maximize,
            metric_value=metric_value,
            axis_getter=axis_getter,
        )
        out.extend(ranked[:n])
    return out


def marginal(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    axis: str,
    metric: Any,
    *,
    canonicalize: Canonicalizer,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Dict[Any, float]:
    """单轴主效应：该轴每个取值下指标的算术均值（在其余所有轴的取值上平均）。

    7.67：`metric` 还可传排序键表达式节点（十类，可任意嵌套）：先 `require_axis` 校验轴，再经 `_normalize_rank_key` +
    `_metric_column` 在**整张 `points`** 上取整列（聚合 / 分组节点基准是整个候选点集，不是单个分组），逐点 `numeric_metric(raw,
    label)`（`None` / 非数值 / bool 报 `指标 ... 不是数值: ...`，主语是归一后指标名或 `describe_sort_key` 文本）后按
    `p.params[canon]` 分桶求算术均值（空桶 0.0）；折成指标名的节点（`kills + 0`）与指标名同列同值，折成常量（`kills - kills`）
    每点同值。指标名字符串与非节点非法值逐字沿用旧口径（循环内 `metric_value` → `未知指标 ...` / 非数值文案）。
    """
    canon = require_axis(axis_names, axis, canonicalize=canonicalize)
    buckets: Dict[Any, List[float]] = {v: [] for v in axis_values[canon]}
    if isinstance(metric, str) or not is_sort_key_node(metric):
        for p in points:
            buckets[p.params[canon]].append(numeric_metric(metric_value(p, metric), metric))
    else:
        key = _normalize_rank_key(metric)
        label = _key_label(key)
        items = list(points)
        column = _metric_column(
            items, key, metric_getter=metric_value, axis_getter=axis_getter
        )
        for p, raw in zip(items, column):
            buckets[p.params[canon]].append(numeric_metric(raw, label))
    return {v: (sum(vals) / len(vals) if vals else 0.0) for v, vals in buckets.items()}


def _pivot_cells(
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    canon_axes: Tuple[str, ...],
    metric: Any,
    metric_value: MetricGetter,
    *,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Dict[Tuple[Any, ...], float]:
    """通用交叉表内核：按 `canon_axes` 分组求指标均值，键按 `axis_values` 顺序做 product 展开。

    7.67：`metric` 还可传排序键表达式节点 —— 节点先经 `_normalize_rank_key` + `_metric_column` 在**整张 `points`** 上取整列
    （聚合 / 分组节点基准是整个候选点集），再逐点 `numeric_metric(raw, label)` 落进对应 (轴取值) 格（空桶 0.0）；指标名与
    非节点非法值逐字沿用旧循环（循环内 `metric_value` → 旧文案）。
    """
    cells: Dict[Tuple[Any, ...], List[float]] = {}
    if isinstance(metric, str) or not is_sort_key_node(metric):
        for p in points:
            key = tuple(p.params[c] for c in canon_axes)
            cells.setdefault(key, []).append(numeric_metric(metric_value(p, metric), metric))
    else:
        rank_key = _normalize_rank_key(metric)
        label = _key_label(rank_key)
        items = list(points)
        column = _metric_column(
            items, rank_key, metric_getter=metric_value, axis_getter=axis_getter
        )
        for p, raw in zip(items, column):
            cell = tuple(p.params[c] for c in canon_axes)
            cells.setdefault(cell, []).append(numeric_metric(raw, label))
    out: Dict[Tuple[Any, ...], float] = {}
    for combo in itertools.product(*(axis_values[c] for c in canon_axes)):
        vals = cells.get(combo, [])
        out[combo] = sum(vals) / len(vals) if vals else 0.0
    return out


def pivot(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    axis_a: str,
    axis_b: str,
    metric: Any,
    *,
    canonicalize: Canonicalizer,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Dict[Tuple[Any, Any], float]:
    """两轴交互表：`(axis_a 取值, axis_b 取值) → 指标均值`（按 `axis_values` 的顺序展开）。

    7.67：`metric` 还可传排序键表达式节点（委托 `_pivot_cells`：先校验两轴不同，再在整张 `points` 上取节点列后逐格求均值；
    `axis_getter` 透传，默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
    """
    ca = require_axis(axis_names, axis_a, canonicalize=canonicalize)
    cb = require_axis(axis_names, axis_b, canonicalize=canonicalize)
    if ca == cb:
        raise ValueError("pivot 需要两个不同的轴")
    return _pivot_cells(
        axis_values, points, (ca, cb), metric, metric_value, axis_getter=axis_getter
    )


def pivot3(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    axis_a: str,
    axis_b: str,
    axis_c: str,
    metric: Any,
    *,
    canonicalize: Canonicalizer,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Dict[Tuple[Any, Any, Any], float]:
    """三轴交叉表：`(a 取值, b 取值, c 取值) → 指标均值`（其余轴取均值；键按 `axis_values` 顺序展开）。

    7.67：`metric` 还可传排序键表达式节点（委托 `_pivot_cells`：先校验三轴互不相同，再在整张 `points` 上取节点列后逐格
    求均值；`axis_getter` 透传，默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
    """
    ca = require_axis(axis_names, axis_a, canonicalize=canonicalize)
    cb = require_axis(axis_names, axis_b, canonicalize=canonicalize)
    cc = require_axis(axis_names, axis_c, canonicalize=canonicalize)
    if len({ca, cb, cc}) != 3:
        raise ValueError("pivot3 需要三个不同的轴")
    return _pivot_cells(
        axis_values, points, (ca, cb, cc), metric, metric_value, axis_getter=axis_getter
    )


def pivot_n(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    axes: Sequence[str],
    metric: Any,
    *,
    canonicalize: Canonicalizer,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Dict[Tuple[Any, ...], float]:
    """通用 N 轴交叉表：`(a 取值, …, n 取值) → 指标均值`（未选中的轴取均值；键按 `axis_values` 顺序展开）。

    - `axes` 必须是非空轴名序列（传单个字符串如 `"sim.compress_ratio"` 会 `ValueError`，须写成 `["sim.compress_ratio"]`）；
    - 每个轴必须属于本网格，且归一后不能重复（`pivot_n 需要 N 个不同的轴`）；
    - 1 个轴与 `marginal` 等价；2 个轴与 `pivot` 等价；3 个轴与 `pivot3` 等价；
    - 键列顺序按 `axes` 给定顺序（第 1 个轴最外层），每个轴按 `axis_values` 顺序展开；
    - 7.67：`metric` 还可传排序键表达式节点（`axes` 校验之后委托 `_pivot_cells`：在整张 `points` 上取节点列后逐格求均值；
      `axis_getter` 透传，默认 `point_axis`）；指标名字符串与非节点非法值走旧口径，报错文案逐字不变。
    """
    if isinstance(axes, str):
        raise ValueError(
            f"axes 必须是轴名序列（如 [{axes!r}]），不能只传一个字符串 {axes!r}"
        )
    axis_list = list(axes)
    if not axis_list:
        raise ValueError("pivot_n 至少需要一个轴")
    canon_axes: List[str] = []
    for a in axis_list:
        ca = require_axis(axis_names, a, canonicalize=canonicalize)
        if ca in canon_axes:
            raise ValueError(
                f"pivot_n 需要 {len(axis_list)} 个不同的轴（{a!r} 重复）"
            )
        canon_axes.append(ca)
    return _pivot_cells(
        axis_values, points, tuple(canon_axes), metric, metric_value, axis_getter=axis_getter
    )


def pareto(
    points: Sequence[Any],
    metrics: Any,
    *,
    maximize: Any = (),
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Any]:
    """多指标帕累托前沿（默认所有指标越小越好，`maximize` 里的指标越大越好），保持网格顺序。

    - 定义：`a` 支配 `b` ⇔ 对每个指标 `a` 都不差于 `b`（minimize 时 `a <= b`，maximize 时 `a >= b`），
      且至少一个指标严格更优；
    - 不被任何其他点支配的点进入前沿；指标向量完全相同的点只保留网格里最先出现的那个；
    - `metrics` 为空、`maximize` 含不在 `metrics` 里的指标、指标未知或为 None → `ValueError`。

    7.66：`metrics` 每项与 `maximize` 每项还可为排序键表达式节点（十类，与 `best_point` / `rank_points` 同口径）：`metrics` 先经
    `_normalize_rank_key` 归一（指标名原样、折成指标名的节点同指标名、折成数值常量的节点 → `float`、其余折叠后节点），`maximize`
    经 `_maximize_key_set` 归一（可直接传单个节点，等价只传一项的序列），成员校验与支配比较都按归一后的键。取值：指标名逐点
    `metric_value`（`None` → `指标 '...' 在该点为 None，无法比较`，与旧口径逐字一致）；节点按 `sort_key_values` 在整个 `points` 上
    求一条 `float` 列（`axis_getter` 透传；逐点 `None` 按算术表达式文案报错；聚合空数值集先抛）；数值常量每点同值；`metrics` 全是
    指标名（含折叠成指标名的节点）时走旧路径（逐点逐指标、报错顺序不变）。`metrics` 为空仍报 `metrics 不能为空`；`maximize` 多余项
    按归一后的键排序后报 `maximize 含有不在 metrics 中的指标: ...`（`describe_sort_key` 文本：`'z'` / `avg_by(g, kills)` / `0.0`）。
    """
    if not metrics:
        raise ValueError("metrics 不能为空")
    names = [_normalize_rank_key(m) for m in metrics]
    max_set = _maximize_key_set(maximize)
    extra = max_set - set(names)
    if extra:
        raise ValueError(_maximize_extra_error(extra, "metrics"))
    items = list(points)
    vectors: List[Tuple[float, ...]] = []
    if all(isinstance(name, str) for name in names):
        for p in items:
            vec: List[float] = []
            for m in names:
                v = metric_value(p, m)
                if v is None:
                    raise ValueError(f"指标 {m!r} 在该点为 None，无法比较")
                num = numeric_metric(v, m)
                vec.append(-num if m in max_set else num)
            vectors.append(tuple(vec))
    else:
        labels = [_key_label(name) for name in names]
        columns: Dict[int, List[Any]] = {}
        context = SortKeyContext(items, metric_getter=metric_value, axis_getter=axis_getter)
        for position, name in enumerate(names):
            columns[position] = _metric_column(
                items, name, metric_getter=metric_value, axis_getter=axis_getter, context=context
            )
        for index, _p in enumerate(items):
            vec = []
            for position, name in enumerate(names):
                raw = columns[position][index]
                if raw is None:
                    raise ValueError(f"指标 {labels[position]!r} 在该点为 None，无法比较")
                num = numeric_metric(raw, labels[position])
                vec.append(-num if name in max_set else num)
            vectors.append(tuple(vec))
    front: List[Any] = []
    for i, p in enumerate(items):
        vi = vectors[i]
        dominated = False
        for j, vj in enumerate(vectors):
            if j == i:
                continue
            if all(b <= a for a, b in zip(vi, vj)):
                if any(b < a for a, b in zip(vi, vj)) or j < i:
                    # 严格优于，或指标向量完全相同但对方先出现
                    dominated = True
                    break
        if not dominated:
            front.append(p)
    return front


def score(
    points: Sequence[Any],
    weights: Mapping[Any, float],
    *,
    maximize: Any = (),
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Tuple[Any, float]]:
    """多指标加权评分：每个指标先在网格内做 min–max 归一化到 `[0, 1]`，再按 `weights` 加权求和。

    - 默认所有指标「越小越好」：`norm = (x − min) / (max − min)`；列在 `maximize` 里的指标
      「越大越好」：`norm = (max − x) / (max − min)`；某指标在所有点上取值相同（`max == min`）→ `norm = 0.0`；
    - 得分越小越好：`score = round(Σ weight × norm, 6)`；返回 `[(point, score), ...]`，按 score 升序
      （稳定排序，并列保持网格顺序）；
    - 校验：`weights` 为空、权重非数值 / 为负、`maximize` 含不在 `weights` 里的指标、指标未知或指标在
      某点为 `None`（如无 kill 时的 `first_kill_step`）→ `ValueError`。

    7.66：`weights` 的键与 `maximize` 每项还可为排序键表达式节点（十类，可任意嵌套；节点是 frozen 数据类、可哈希，直接作
    `weights` 的键）：键先经 `_normalize_rank_key` 归一（指标名原样、折成指标名的节点同指标名、折成数值常量的节点 → `float`、
    其余折叠后节点），权重校验、`maximize` 成员校验（`_maximize_key_set`，可直接传单个节点）、归一化与打分都按归一后的键；两个
    不同键归一后相同（如 `"kills"` 与 `kills + 0`）报 `weights 含有重复指标 'kills'`（`describe_sort_key` 文本）；权重非数值 /
    为负、多余 `maximize` 项的文案主语为归一后的指标名或 `describe_sort_key` 文本（字符串时与旧口径逐字一致）。取值：指标名逐点
    `metric_value`（`None` → `指标 '...' 在该点为 None，无法评分`），节点按 `sort_key_values` 在整个 `points` 上求一条 `float` 列
    （`axis_getter` 透传；逐点 `None` 按算术表达式文案报错），数值常量每点同值（`span == 0` → `norm = 0.0`）；`weights` 全是指标名
    （含折叠成指标名的节点）时走旧路径；校验顺序不变（`weights` 为空 → 逐项权重校验 → `maximize` 成员校验 → `points` 为空返回 `[]`）。
    """
    if not weights:
        raise ValueError("weights 不能为空")
    names: List[Any] = []
    w: Dict[Any, float] = {}
    for raw_name, val in weights.items():
        name = _normalize_rank_key(raw_name)
        label = _key_label(name)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"权重 {label!r} 不是数值: {val!r}")
        if val < 0:
            raise ValueError(f"权重 {label!r} 不能为负: {val!r}")
        if name in w:
            raise ValueError(f"weights 含有重复指标 {describe_sort_key(name)}")
        names.append(name)
        w[name] = float(val)
    max_set = _maximize_key_set(maximize)
    extra = max_set - set(names)
    if extra:
        raise ValueError(_maximize_extra_error(extra, "weights"))
    items = list(points)
    if not items:
        return []
    raw: Dict[Any, List[float]] = {}
    if all(isinstance(name, str) for name in names):
        for name in names:
            vals: List[float] = []
            for p in items:
                v = metric_value(p, name)
                if v is None:
                    raise ValueError(f"指标 {name!r} 在该点为 None，无法评分")
                vals.append(numeric_metric(v, name))
            raw[name] = vals
    else:
        context = SortKeyContext(items, metric_getter=metric_value, axis_getter=axis_getter)
        for name in names:
            label = _key_label(name)
            vals = []
            for v in _metric_column(
                items, name, metric_getter=metric_value, axis_getter=axis_getter, context=context
            ):
                if v is None:
                    raise ValueError(f"指标 {label!r} 在该点为 None，无法评分")
                vals.append(numeric_metric(v, label))
            raw[name] = vals
    lo = {n: min(vs) for n, vs in raw.items()}
    hi = {n: max(vs) for n, vs in raw.items()}
    out: List[Tuple[Any, float]] = []
    for i, p in enumerate(items):
        total = 0.0
        for name in names:
            span = hi[name] - lo[name]
            if span <= 0.0:
                norm = 0.0
            elif name in max_set:
                norm = (hi[name] - raw[name][i]) / span
            else:
                norm = (raw[name][i] - lo[name]) / span
            total += w[name] * norm
        out.append((p, round(total, 6)))
    out.sort(key=lambda item: item[1])
    return out


def rows(
    points: Sequence[Any],
    metrics: Sequence[Any],
    *,
    metric_value: MetricGetter,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[Dict[str, Any]]:
    """展开成表格行：每行 = 各轴取值 + 指定指标（按 `points` 顺序）。

    7.67：`metrics` 每项还可为排序键表达式节点（十类，可任意嵌套）：

    - `metrics` 全是指标名字符串 / 非节点值时走旧行循环（逐点逐项 `metric_value(p, m)`，报错时机与文案逐字不变；空点集
      返回 `[]` 且不求值）；
    - 含至少一个排序键节点时走列路径：每个节点先经 `_normalize_rank_key` + `_metric_column` 在**整张 `points`** 上取整列
      （聚合 / 分组节点基准是整个候选点集；`axis_getter` 透传，默认 `point_axis`），列名（字典键）是归一后的指标名
      （`kills + 0` → `"kills"`，与指标名列同键同值）或 `describe_sort_key` 文本（`avg_by(g, kills)`、
      `(kills - avg_by(g, kills))`、`0.0`）；指标名列与非法非节点列仍逐点 `metric_value(p, m)`（原样作键）；同名后写的列
      覆盖先写的（与旧 `rows(["kills", "kills"])` 行为一致）；列按 `metrics` 给定顺序逐列求值；
    - 7.69：含节点的列路径改让所有节点列共用一个 `SortKeyContext`（`_metric_column(..., context=context)`）—— 跨列共享聚合表
      （`rows(pts, [avg_by(g, kills), kills - avg_by(g, kills)])` 里 `avg_by(g, kills)` 只算一次）并对归一后相同的节点列复用整列缓存
      （重复的 `avg_by(g, kills)` 或折叠等价节点只算第一遍）；指标名列仍逐点 `metric_value(p, m)`（不走上下文，与旧口径一致）；
    - 空点集上节点列按 `sort_key_values` 边界（逐点表达式得 `[]`、裸聚合如 `avg(kills)` 报「没有任何数值」）。
    """
    metrics_list = list(metrics)
    if all(isinstance(m, str) or not is_sort_key_node(m) for m in metrics_list):
        out: List[Dict[str, Any]] = []
        for p in points:
            row: Dict[str, Any] = dict(p.params)
            for m in metrics_list:
                row[m] = metric_value(p, m)
            out.append(row)
        return out
    items = list(points)
    columns: List[Tuple[Any, List[Any]]] = []
    context: Optional[SortKeyContext] = None
    for m in metrics_list:
        if isinstance(m, str) or not is_sort_key_node(m):
            columns.append((m, [metric_value(p, m) for p in items]))
            continue
        key = _normalize_rank_key(m)
        name = key if isinstance(key, str) else _key_label(key)
        if not isinstance(key, (str, float)) and context is None:
            context = SortKeyContext(items, metric_getter=metric_value, axis_getter=axis_getter)
        columns.append(
            (
                name,
                _metric_column(
                    items,
                    key,
                    metric_getter=metric_value,
                    axis_getter=axis_getter,
                    context=context,
                ),
            )
        )
    out: List[Dict[str, Any]] = []
    for index, p in enumerate(items):
        row: Dict[str, Any] = dict(p.params)
        for name, column in columns:
            row[name] = column[index]
        out.append(row)
    return out
