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

所有函数只读 `point.params` 与 `metric_value(point, name)`，不要求具体 dataclass 类型：
`lmkd_whatif.WhatIfResult` 与 `memcg_whatif.MemcgWhatIfResult` 的同名方法都是一行委托到本模块，
两边行为与报错文案由同一份实现保证一致。
"""
from __future__ import annotations

import itertools
import math
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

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
    points: Sequence[Any], metric: str, *, metric_value: MetricGetter
) -> List[Any]:
    """按 `points` 顺序列出各点的指标值（见调用方的 `metric_value`）。"""
    return [metric_value(p, metric) for p in points]


def best_point(
    points: Sequence[Any],
    metric: str,
    *,
    minimize: bool = True,
    metric_value: MetricGetter,
) -> Any:
    """按数值指标找最优（最小 / 最大）的点；指标为 None 或非数值时 `ValueError`（并列取先出现的点）。"""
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


def _check_rank_args(metric: Any, maximize: Any) -> None:
    """7.44：`rank_points` / `top_points` 的公共入参校验（`metric` 非空字符串 → `maximize` 必须是 bool）。"""
    if not isinstance(metric, str) or not metric:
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
    metric: str,
    *,
    maximize: bool = False,
    metric_value: MetricGetter,
) -> List[Tuple[Any, float]]:
    """按单个数值指标对点 / 行做全排序（7.44），返回 `[(point, 指标值), ...]`（指标值已转 float）。

    - `metric` 必须是非空字符串（否则 `ValueError("metric 必须是非空字符串，得到 ...")`）；`maximize` 必须是 bool
      （否则 `ValueError("maximize 必须是 bool，得到 ...")`）；
    - 默认 `maximize=False` 越小越好（与 `best_point(minimize=True)` / `pareto` / `score` 同一默认方向），
      `maximize=True` 越大越好；
    - 指标取值与 `values()` 同口径（调用方的 `metric_value`）：某点为 `None` 报
      `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与 `best_point` 逐字一致）；非数值
      （bool / str / list 等）报 `指标 '...' 不是数值: ...`（`numeric_metric`）；`NaN` 报
      `指标 '...' 在该点为 NaN，无法排序`；
    - 稳定排序：取值并列时保持 `points` 里的先后顺序；点 / 行对象直接复用，不改入参；`points` 为空报
      `ValueError("points 不能为空")`（与 `best_point` 同文案）。
    """
    _check_rank_args(metric, maximize)
    items = list(points)
    if not items:
        raise ValueError("points 不能为空")
    scored: List[Tuple[int, Any, float]] = []
    for index, point in enumerate(items):
        value = metric_value(point, metric)
        if value is None:
            raise ValueError(
                f"指标 {metric!r} 在该点为 None（如无 kill 时 first_kill_step），无法比较"
            )
        num = numeric_metric(value, metric)
        if math.isnan(num):
            raise ValueError(f"指标 {metric!r} 在该点为 NaN，无法排序")
        scored.append((index, point, num))
    scored.sort(key=lambda item: (-item[2] if maximize else item[2], item[0]))
    return [(point, num) for _index, point, num in scored]


def top_points(
    points: Sequence[Any],
    metric: str,
    n: int,
    *,
    maximize: bool = False,
    metric_value: MetricGetter,
) -> List[Tuple[Any, float]]:
    """按单个数值指标取前 `n` 名（7.44），返回 `[(point, 指标值), ...]`（长度 `min(n, 点数)`）。

    校验顺序：`metric` 非空字符串 → `maximize` 必须是 bool → `n` 是 `>= 1` 的 int（`check_top_n`，`bool` 不算）→
    `points` 不能为空；排序与报错口径同 `rank_points`（并列保持原顺序、`None` / 非数值 / `NaN` / 未知指标原样抛）。
    `n` 大于点数时返回全部点的全排序（不报错）；点 / 行对象直接复用，不改入参。
    """
    _check_rank_args(metric, maximize)
    check_top_n(n)
    return rank_points(points, metric, maximize=maximize, metric_value=metric_value)[:n]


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


def check_rank_metrics(metrics: Any) -> Tuple[str, ...]:
    """校验多指标排序（7.46）的 `metrics`：非空、每项为非空字符串、不能重复；返回 `tuple[str, ...]`。

    - 单个字符串（如 `"kills"`）报 `metrics 必须是指标名序列（如 ['kills']），不能只传一个字符串 'kills'`；
      bytes / 映射 / 非可迭代对象报 `metrics 必须是指标名序列，得到 ...`；
    - 空序列报 `metrics 不能为空`；某项不是非空字符串报 `metrics 里的每个指标名必须是非空字符串，得到 ...`；
    - 重复指标报 `metrics 不能有重复指标 'kills'`。
    """
    items = _name_sequence(metrics, "metrics", "指标名")
    if not items:
        raise ValueError("metrics 不能为空")
    names: List[str] = []
    for item in items:
        if not isinstance(item, str) or not item:
            raise ValueError(f"metrics 里的每个指标名必须是非空字符串，得到 {item!r}")
        if item in names:
            raise ValueError(f"metrics 不能有重复指标 {item!r}")
        names.append(item)
    return tuple(names)


def _maximize_names(maximize: Any, names: Sequence[str]) -> "frozenset[str]":
    """校验多指标排序（7.46）的 `maximize`：单个指标名或指标名序列（默认 `()` = 全部越小越好）。

    - 单个字符串（如 `"kills"`）等价于 `["kills"]`；bytes / 映射 / 非可迭代（含 `True`、`None`）报
      `maximize 必须是指标名序列或单个指标名，得到 ...`；
    - 某项不是非空字符串报 `maximize 里的每个指标名必须是非空字符串，得到 ...`；
    - 含不在 `metrics` 里的指标报 `maximize 含有不在 metrics 中的指标: 'x'`（与 `pareto` / `score` 同文案）。
    """
    if isinstance(maximize, str):
        raw: List[Any] = [maximize]
    elif isinstance(maximize, (bytes, bytearray, Mapping)):
        raise ValueError(f"maximize 必须是指标名序列或单个指标名，得到 {maximize!r}")
    else:
        try:
            raw = list(maximize)
        except TypeError:
            raise ValueError(
                f"maximize 必须是指标名序列或单个指标名，得到 {maximize!r}"
            ) from None
    for item in raw:
        if not isinstance(item, str) or not item:
            raise ValueError(f"maximize 里的每个指标名必须是非空字符串，得到 {item!r}")
    max_set = set(raw)
    extra = sorted(max_set - set(names))
    if extra:
        raise ValueError(f"maximize 含有不在 metrics 中的指标: {extra[0]!r}")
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


def rank_points_multi(
    points: Sequence[Any],
    metrics: Any,
    *,
    maximize: Any = (),
    metric_value: MetricGetter,
) -> List[Tuple[Any, Tuple[float, ...]]]:
    """按多个数值指标做字典序全排序（7.46），返回 `[(point, (指标值, ...)), ...]`（指标值按 `metrics` 顺序的 float）。

    - 校验顺序：`metrics`（`check_rank_metrics`：非空、每项非空字符串、不重复）→ `maximize`（`_maximize_names`：指标名
      序列或单个指标名，必须都在 `metrics` 里）→ `points` 不能为空；全部是 `ValueError`；
    - 方向：默认所有指标越小越好；列在 `maximize` 里的指标越大越好（与 `pareto` / `score` 同一约定）；
    - 字典序：先比 `metrics[0]`，相等再比 `metrics[1]`，依此类推；整个指标向量完全并列时保持 `points` 原有先后；
    - 取值口径同 `rank_points`：`None` → `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`、
      非数值 → `numeric_metric`、`NaN` → `指标 '...' 在该点为 NaN，无法排序`；
    - 稳定排序、点 / 行对象直接复用、不改入参；返回的指标值元组按 `metrics` 顺序、不取负号（`maximize` 只影响排序方向）。
    """
    names = check_rank_metrics(metrics)
    max_set = _maximize_names(maximize, names)
    items = list(points)
    if not items:
        raise ValueError("points 不能为空")
    scored: List[Tuple[Tuple[float, ...], int, Any, Tuple[float, ...]]] = []
    for index, point in enumerate(items):
        vals = tuple(_metric_float(metric_value(point, m), m) for m in names)
        key = tuple(-v if m in max_set else v for m, v in zip(names, vals))
        scored.append((key, index, point, vals))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [(point, vals) for _key, _index, point, vals in scored]


def top_points_multi(
    points: Sequence[Any],
    metrics: Any,
    n: int,
    *,
    maximize: Any = (),
    metric_value: MetricGetter,
) -> List[Tuple[Any, Tuple[float, ...]]]:
    """按多个数值指标做字典序取前 `n` 名（7.46），返回 `[(point, (指标值, ...)), ...]`。

    校验顺序：`metrics` → `maximize` → `n`（`check_top_n`：`>= 1` 的 int、`bool` 不算）→ `points` 不能为空；
    排序与报错口径同 `rank_points_multi`；`n` 大于点数时返回全部点的全排序（不报错）；不改入参。
    """
    names = check_rank_metrics(metrics)
    max_set = _maximize_names(maximize, names)
    check_top_n(n)
    return rank_points_multi(
        points, names, maximize=tuple(sorted(max_set)), metric_value=metric_value
    )[:n]


def top_points_by_group(
    points: Sequence[Any],
    metric: str,
    n: int,
    group_by: Any,
    *,
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    canonicalize: Canonicalizer,
    maximize: bool = False,
    metric_value: MetricGetter,
) -> List[Tuple[Any, float]]:
    """按一个或多个轴分组、每组内按单个数值指标取前 `n` 名（7.46），返回展平的 `[(point, 指标值), ...]`。

    - 校验顺序：`metric` 非空字符串 → `maximize` 必须是 bool（`_check_rank_args`）→ `n`（`check_top_n`）→
      `group_by` → `points` 不能为空；
    - `group_by` 规则同 `pivot_n`：单个字符串 / bytes / 映射 / 非可迭代报 `group_by 必须是轴名序列（如 [...]），不能
      只传一个字符串 '...'` / `group_by 必须是轴名序列，得到 ...`；空序列报 `group_by 不能为空`；每个轴名必须是非空
      字符串（否则 `group_by 里的每个轴名必须是非空字符串，得到 ...`）；轴名经 `require_axis` 归一且须属于本网格
      （`未知轴 '...'（本网格的轴: ...）` / `无法识别的轴名 ...`）；归一后重复报
      `group_by 需要 N 个不同的轴（'...' 重复）`；
    - 分组与顺序：分组键 = 点在 `group_by` 各轴上的取值元组；各组按 `group_by` 轴顺序对 `axis_values` 做
      `itertools.product`（第 1 个轴最外层）依次输出、没有点的组跳过；组内用 `rank_points` 稳定排序取前
      `min(n, 组内点数)` 名（并列保持原顺序），返回展平后的扁平顺序；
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
        ranked = rank_points(group, metric, maximize=maximize, metric_value=metric_value)
        out.extend(ranked[:n])
    return out


def marginal(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    axis: str,
    metric: str,
    *,
    canonicalize: Canonicalizer,
    metric_value: MetricGetter,
) -> Dict[Any, float]:
    """单轴主效应：该轴每个取值下指标的算术均值（在其余所有轴的取值上平均）。"""
    canon = require_axis(axis_names, axis, canonicalize=canonicalize)
    buckets: Dict[Any, List[float]] = {v: [] for v in axis_values[canon]}
    for p in points:
        buckets[p.params[canon]].append(numeric_metric(metric_value(p, metric), metric))
    return {v: (sum(vals) / len(vals) if vals else 0.0) for v, vals in buckets.items()}


def _pivot_cells(
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    canon_axes: Tuple[str, ...],
    metric: str,
    metric_value: MetricGetter,
) -> Dict[Tuple[Any, ...], float]:
    """通用交叉表内核：按 `canon_axes` 分组求指标均值，键按 `axis_values` 顺序做 product 展开。"""
    cells: Dict[Tuple[Any, ...], List[float]] = {}
    for p in points:
        key = tuple(p.params[c] for c in canon_axes)
        cells.setdefault(key, []).append(numeric_metric(metric_value(p, metric), metric))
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
    metric: str,
    *,
    canonicalize: Canonicalizer,
    metric_value: MetricGetter,
) -> Dict[Tuple[Any, Any], float]:
    """两轴交互表：`(axis_a 取值, axis_b 取值) → 指标均值`（按 `axis_values` 的顺序展开）。"""
    ca = require_axis(axis_names, axis_a, canonicalize=canonicalize)
    cb = require_axis(axis_names, axis_b, canonicalize=canonicalize)
    if ca == cb:
        raise ValueError("pivot 需要两个不同的轴")
    return _pivot_cells(axis_values, points, (ca, cb), metric, metric_value)


def pivot3(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    axis_a: str,
    axis_b: str,
    axis_c: str,
    metric: str,
    *,
    canonicalize: Canonicalizer,
    metric_value: MetricGetter,
) -> Dict[Tuple[Any, Any, Any], float]:
    """三轴交叉表：`(a 取值, b 取值, c 取值) → 指标均值`（其余轴取均值；键按 `axis_values` 顺序展开）。"""
    ca = require_axis(axis_names, axis_a, canonicalize=canonicalize)
    cb = require_axis(axis_names, axis_b, canonicalize=canonicalize)
    cc = require_axis(axis_names, axis_c, canonicalize=canonicalize)
    if len({ca, cb, cc}) != 3:
        raise ValueError("pivot3 需要三个不同的轴")
    return _pivot_cells(axis_values, points, (ca, cb, cc), metric, metric_value)


def pivot_n(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    points: Sequence[Any],
    axes: Sequence[str],
    metric: str,
    *,
    canonicalize: Canonicalizer,
    metric_value: MetricGetter,
) -> Dict[Tuple[Any, ...], float]:
    """通用 N 轴交叉表：`(a 取值, …, n 取值) → 指标均值`（未选中的轴取均值；键按 `axis_values` 顺序展开）。

    - `axes` 必须是非空轴名序列（传单个字符串如 `"sim.compress_ratio"` 会 `ValueError`，须写成 `["sim.compress_ratio"]`）；
    - 每个轴必须属于本网格，且归一后不能重复（`pivot_n 需要 N 个不同的轴`）；
    - 1 个轴与 `marginal` 等价；2 个轴与 `pivot` 等价；3 个轴与 `pivot3` 等价；
    - 键列顺序按 `axes` 给定顺序（第 1 个轴最外层），每个轴按 `axis_values` 顺序展开。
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
    return _pivot_cells(axis_values, points, tuple(canon_axes), metric, metric_value)


def pareto(
    points: Sequence[Any],
    metrics: Sequence[str],
    *,
    maximize: Sequence[str] = (),
    metric_value: MetricGetter,
) -> List[Any]:
    """多指标帕累托前沿（默认所有指标越小越好，`maximize` 里的指标越大越好），保持网格顺序。

    - 定义：`a` 支配 `b` ⇔ 对每个指标 `a` 都不差于 `b`（minimize 时 `a <= b`，maximize 时 `a >= b`），
      且至少一个指标严格更优；
    - 不被任何其他点支配的点进入前沿；指标向量完全相同的点只保留网格里最先出现的那个；
    - `metrics` 为空、`maximize` 含不在 `metrics` 里的指标、指标未知或为 None → `ValueError`。
    """
    if not metrics:
        raise ValueError("metrics 不能为空")
    max_set = set(maximize)
    extra = sorted(max_set - set(metrics))
    if extra:
        raise ValueError(f"maximize 含有不在 metrics 中的指标: {extra[0]!r}")
    vectors: List[Tuple[float, ...]] = []
    for p in points:
        vec: List[float] = []
        for m in metrics:
            v = metric_value(p, m)
            if v is None:
                raise ValueError(f"指标 {m!r} 在该点为 None，无法比较")
            num = numeric_metric(v, m)
            vec.append(-num if m in max_set else num)
        vectors.append(tuple(vec))
    front: List[Any] = []
    for i, p in enumerate(points):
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
    weights: Mapping[str, float],
    *,
    maximize: Sequence[str] = (),
    metric_value: MetricGetter,
) -> List[Tuple[Any, float]]:
    """多指标加权评分：每个指标先在网格内做 min–max 归一化到 `[0, 1]`，再按 `weights` 加权求和。

    - 默认所有指标「越小越好」：`norm = (x − min) / (max − min)`；列在 `maximize` 里的指标
      「越大越好」：`norm = (max − x) / (max − min)`；某指标在所有点上取值相同（`max == min`）→ `norm = 0.0`；
    - 得分越小越好：`score = round(Σ weight × norm, 6)`；返回 `[(point, score), ...]`，按 score 升序
      （稳定排序，并列保持网格顺序）；
    - 校验：`weights` 为空、权重非数值 / 为负、`maximize` 含不在 `weights` 里的指标、指标未知或指标在
      某点为 `None`（如无 kill 时的 `first_kill_step`）→ `ValueError`。
    """
    if not weights:
        raise ValueError("weights 不能为空")
    names = list(weights.keys())
    w: Dict[str, float] = {}
    for name in names:
        val = weights[name]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"权重 {name!r} 不是数值: {val!r}")
        if val < 0:
            raise ValueError(f"权重 {name!r} 不能为负: {val!r}")
        w[name] = float(val)
    max_set = set(maximize)
    extra = sorted(max_set - set(names))
    if extra:
        raise ValueError(f"maximize 含有不在 weights 中的指标: {extra[0]!r}")
    if not points:
        return []
    raw: Dict[str, List[float]] = {}
    for name in names:
        vals: List[float] = []
        for p in points:
            v = metric_value(p, name)
            if v is None:
                raise ValueError(f"指标 {name!r} 在该点为 None，无法评分")
            vals.append(numeric_metric(v, name))
        raw[name] = vals
    lo = {n: min(vs) for n, vs in raw.items()}
    hi = {n: max(vs) for n, vs in raw.items()}
    out: List[Tuple[Any, float]] = []
    for i, p in enumerate(points):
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
    points: Sequence[Any], metrics: Sequence[str], *, metric_value: MetricGetter
) -> List[Dict[str, Any]]:
    """展开成表格行：每行 = 各轴取值 + 指定指标（按 `points` 顺序）。"""
    out: List[Dict[str, Any]] = []
    for p in points:
        row: Dict[str, Any] = dict(p.params)
        for m in metrics:
            row[m] = metric_value(p, m)
        out.append(row)
    return out
