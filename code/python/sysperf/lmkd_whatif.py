"""LMKD 参数联合 what-if 扫描（`ro.lmk.*` × PSI 反压阈值 → 指标表 / 主效应 / 交互表）。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md` 第 7.8 节、`knowledge/02-lmkd-psi.md` 第 4.4 节。

单参数 what-if（一次只改一个字段、回放一次 `MemorySimulator`）只能看到“主效应”；调 lmkd 参数时更常见的问题是
“两个参数一起改会怎样”：例如把 `ro.lmk.thrashing_limit` 调低、同时把 PSI 反压阈值也调低，谁先让策略杀进程？
反压提前回收把 direct 步摊平以后，thrashing 门槛还有没有机会触发？本模块把这类问题做成可单测的笛卡尔积扫描：

- 轴（axis）是「参数名 → 取值序列」，支持六种写法：
  - `ro.lmk.<属性>`（`lmkd_props.PROPERTY_SPECS` 的 18 个属性名，经 `FIELD_TO_PROPERTY` 归一成 `lmkd.<字段>`）；
  - `lmkd.<LmkdConfig 字段>`（如 `lmkd.thrashing_limit`、`lmkd.lowmem_min_oom_score`）；
  - `backpressure.<PsiBackpressureConfig 字段>`：`some_threshold / full_threshold / target_margin_kb` 以及反压换出代价系数 `swap_cost_some_per_mb / compress_ms_per_mb`；
  - `swap_cost.<SwapCostConfig 字段>`：全部换出代价模型 `swap_cost_some_per_mb / compress_ms_per_mb / scope`（`scope ∈ {"all", "backpressure"}`，见 knowledge/12 7.10 节）；
  - `sim.<SimConfig 标量数值字段>`：`zram_limit_kb / compress_ratio / low_watermark_kb / min_watermark_kb / mem_total_kb / swap_total_kb / kill_timeout_ms / reclaim_adj_threshold / psi_kill_level / direct_reclaim_step_ms / refault_kb_per_step`（见 knowledge/12 7.11 节；嵌套配置 `lmkd / psi / psi_backpressure / refault / swap_cost / swap_in`、bool 与字符串字段不可作轴）；
  - `swap_in.<SwapInConfig 字段>`：zram 换入缺页模型 `page_kb / fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb`（见 knowledge/12 7.13、7.14 节）。
- `run_grid(base, processes_factory, steps, axes, *, free_kb=None, max_points=256)` 对每个组合：
  `make_config` → 新建 `MemorySimulator`（进程由 `processes_factory()` 每次重新构造）→ `run(steps)` →
  收集 `summary()` 与出现 kill 的步序号；
- `WhatIfResult` 提供 `find` / `values` / `best` / `marginal`（单轴均值 = 主效应）/ `pivot`（两轴交叉表 = 交互）/
  `pivot3`（三轴交叉表）/ `score`（多指标 min–max 归一化加权评分排名）/ `rows`。

约束（都会抛 `ValueError`，信息里带出错的轴或组合）：
- `axes` 不能为空；每个轴的取值不能为空；轴名归一后不能重复；总点数不能超过 `max_points`（默认 256）；
- 用 `lmkd.*` / `ro.lmk.*` 轴要求 `base.lmkd` 已设置（扫描只在策略模式下有意义）；
- 用 `backpressure.*` 轴要求 `base.psi_backpressure` 已设置（且 `base.psi` 非 None，由 `MemorySimulator` 校验）；
- 用 `swap_cost.*` 轴要求 `base.swap_cost` 已设置（`SwapCostConfig`，同样要求 `base.psi` 非 None）；
- 用 `swap_in.*` 轴要求 `base.swap_in` 已设置（`SwapInConfig`；取值合法性与 `cost_some_per_mb > 0` 需要 `psi` 由 `MemorySimulator` 校验）；
- `sim.*` 轴无前提条件（`SimConfig` 字段总有默认值），取值合法性由 `MemorySimulator` 构造时校验；
- 某个组合本身非法（如 `lowmem_min_oom_score=150`、`some_threshold=150`）时，异常信息以
  `参数组合 {...} 非法:` 开头，保留原始 `ValueError` 说明作为 `__cause__`。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, fields, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .lmkd_policy import LmkdConfig
from .lmkd_props import PROPERTY_SPECS
from .psi_dynamics import PsiBackpressureConfig
from .reclaim_sim import MemorySimulator, SimConfig, SimProcess
from .swap_cost import SwapCostConfig
from .swapin import SwapInConfig

# 可作为轴的配置类的字段名
LMKD_FIELDS = frozenset(f.name for f in fields(LmkdConfig))
BACKPRESSURE_FIELDS = frozenset(f.name for f in fields(PsiBackpressureConfig))
SWAP_COST_FIELDS = frozenset(f.name for f in fields(SwapCostConfig))
SWAP_IN_FIELDS = frozenset(f.name for f in fields(SwapInConfig))
# SimConfig 自身可作为轴的标量数值字段（排除 bool、str 与嵌套配置对象）
SIM_FIELDS = frozenset(
    f.name
    for f in fields(SimConfig)
    if not isinstance(f.default, bool) and isinstance(f.default, (int, float))
)

# 派生指标（不在 summary 里）
DERIVED_METRICS = ("first_kill_step", "kill_steps")

DEFAULT_MAX_POINTS = 256

LMKD_AXIS_PREFIX = "lmkd."
BACKPRESSURE_AXIS_PREFIX = "backpressure."
SWAP_COST_AXIS_PREFIX = "swap_cost."
SIM_AXIS_PREFIX = "sim."
SWAP_IN_AXIS_PREFIX = "swap_in."


def normalize_axis(name: str) -> Tuple[str, str]:
    """把轴名归一成 `(kind, field)`，kind ∈ {"lmkd", "backpressure", "swap_cost", "sim", "swap_in"}。

    - `ro.lmk.<属性>`（`PROPERTY_SPECS` 内）→ `("lmkd", <LmkdConfig 字段>)`；
    - `lmkd.<字段>` → `("lmkd", <字段>)`（字段必须在 `LmkdConfig` 里）；
    - `backpressure.<字段>` → `("backpressure", <字段>)`（`PsiBackpressureConfig` 字段：some/full 阈值、目标余量、换出代价系数）；
    - `swap_cost.<字段>` → `("swap_cost", <字段>)`（`SwapCostConfig` 字段：两代价系数与 scope）；
    - `sim.<字段>` → `("sim", <字段>)`（`SimConfig` 的标量数值字段，如 `zram_limit_kb` / `compress_ratio` / `low_watermark_kb`）；
    - `swap_in.<字段>` → `("swap_in", <字段>)`（`SwapInConfig` 字段：`page_kb / fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb`）；
    - 其他写法 → `ValueError`。
    """
    if not isinstance(name, str) or not name:
        raise ValueError(f"轴名必须是非空字符串，收到 {name!r}")
    spec = PROPERTY_SPECS.get(name)
    if spec is not None:
        return "lmkd", spec[0]
    if name.startswith(LMKD_AXIS_PREFIX):
        field = name[len(LMKD_AXIS_PREFIX):]
        if field not in LMKD_FIELDS:
            raise ValueError(f"未知的 LmkdConfig 字段: {name}")
        return "lmkd", field
    if name.startswith(BACKPRESSURE_AXIS_PREFIX):
        field = name[len(BACKPRESSURE_AXIS_PREFIX):]
        if field not in BACKPRESSURE_FIELDS:
            raise ValueError(f"未知的 PsiBackpressureConfig 字段: {name}")
        return "backpressure", field
    if name.startswith(SWAP_COST_AXIS_PREFIX):
        field = name[len(SWAP_COST_AXIS_PREFIX):]
        if field not in SWAP_COST_FIELDS:
            raise ValueError(f"未知的 SwapCostConfig 字段: {name}")
        return "swap_cost", field
    if name.startswith(SWAP_IN_AXIS_PREFIX):
        field = name[len(SWAP_IN_AXIS_PREFIX):]
        if field not in SWAP_IN_FIELDS:
            raise ValueError(f"未知的 SwapInConfig 字段: {name}")
        return "swap_in", field
    if name.startswith(SIM_AXIS_PREFIX):
        field = name[len(SIM_AXIS_PREFIX):]
        if field not in SIM_FIELDS:
            raise ValueError(f"未知的 SimConfig 轴字段: {name}")
        return "sim", field
    raise ValueError(
        f"无法识别的轴名 {name!r}（支持 ro.lmk.* 属性、lmkd.<LmkdConfig 字段>、backpressure.<字段>、swap_cost.<字段>、sim.<字段>、swap_in.<字段>）"
    )


def canonical_axis_name(name: str) -> str:
    """轴名的规范写法：`lmkd.<字段>` / `backpressure.<字段>` / `swap_cost.<字段>` / `sim.<字段>` / `swap_in.<字段>`（`ro.lmk.*` 会被映射成 `lmkd.<字段>`）。"""
    kind, field = normalize_axis(name)
    return f"{kind}.{field}"


def make_config(base: SimConfig, params: Dict[str, Any]) -> SimConfig:
    """按 `params`（轴名 → 值）替换 `base` 得到新配置，`base`（frozen）不被修改。

    `lmkd.*` / `ro.lmk.*` 轴要求 `base.lmkd` 非 None，`backpressure.*` 轴要求 `base.psi_backpressure`
    非 None，`swap_cost.*` 轴要求 `base.swap_cost` 非 None，`swap_in.*` 轴要求 `base.swap_in` 非 None，
    否则 `ValueError`；`sim.*` 轴直接替换
    `SimConfig` 自身字段、无前提条件。`LmkdConfig` 的字段校验在 `replace` 时立即触发；
    `PsiBackpressureConfig` / `SwapCostConfig` / `SwapInConfig` 与 `SimConfig` 的取值校验在构造
    `MemorySimulator` 时触发（`_validate_config` / `validate_backpressure_config` / `validate_swap_cost_config` /
    `validate_swap_in_config`）。
    """
    sim_updates: Dict[str, Any] = {}
    lmkd_updates: Dict[str, Any] = {}
    bp_updates: Dict[str, Any] = {}
    swap_cost_updates: Dict[str, Any] = {}
    swap_in_updates: Dict[str, Any] = {}
    for name, value in params.items():
        kind, field = normalize_axis(name)
        if kind == "lmkd":
            lmkd_updates[field] = value
        elif kind == "backpressure":
            bp_updates[field] = value
        elif kind == "swap_cost":
            swap_cost_updates[field] = value
        elif kind == "swap_in":
            swap_in_updates[field] = value
        else:
            sim_updates[field] = value
    cfg = base
    if sim_updates:
        cfg = replace(cfg, **sim_updates)
    if lmkd_updates:
        if cfg.lmkd is None:
            raise ValueError("lmkd.* / ro.lmk.* 轴需要 base 配置已设置 lmkd（LmkdConfig）")
        cfg = replace(cfg, lmkd=replace(cfg.lmkd, **lmkd_updates))
    if bp_updates:
        if cfg.psi_backpressure is None:
            raise ValueError(
                "backpressure.* 轴需要 base 配置已设置 psi_backpressure（PsiBackpressureConfig）"
            )
        cfg = replace(cfg, psi_backpressure=replace(cfg.psi_backpressure, **bp_updates))
    if swap_cost_updates:
        if cfg.swap_cost is None:
            raise ValueError("swap_cost.* 轴需要 base 配置已设置 swap_cost（SwapCostConfig）")
        cfg = replace(cfg, swap_cost=replace(cfg.swap_cost, **swap_cost_updates))
    if swap_in_updates:
        if cfg.swap_in is None:
            raise ValueError("swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）")
        cfg = replace(cfg, swap_in=replace(cfg.swap_in, **swap_in_updates))
    return cfg


@dataclass(frozen=True)
class WhatIfPoint:
    """网格里的一个参数组合及其回放结果。"""

    params: Dict[str, Any]  # 规范轴名 → 本点取值
    summary: Dict[str, Any]  # MemorySimulator.summary() 原样结果
    kill_steps: Tuple[int, ...] = ()  # 出现 kill（任一 KillEvent）的步序号（1-based）

    @property
    def first_kill_step(self) -> Optional[int]:
        """首次出现 kill 的步序号（1-based）；整段回放没有 kill 为 None。"""
        return self.kill_steps[0] if self.kill_steps else None


def metric_value(point: WhatIfPoint, name: str) -> Any:
    """取指标值：`summary()` 字段名，或派生指标 `first_kill_step` / `kill_steps`（后者为出现 kill 的步数）。"""
    if name == "first_kill_step":
        return point.first_kill_step
    if name == "kill_steps":
        return len(point.kill_steps)
    if name in point.summary:
        return point.summary[name]
    raise ValueError(f"未知指标 {name!r}（可用 summary 字段、first_kill_step、kill_steps）")


def _numeric(value: Any, metric: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"指标 {metric!r} 不是数值: {value!r}")
    return float(value)


def _format_params(params: Dict[str, Any]) -> str:
    return "{" + ", ".join(f"{k}={v!r}" for k, v in params.items()) + "}"


@dataclass(frozen=True)
class WhatIfResult:
    """`run_grid` 的返回值：轴定义 + 每个组合的点 + 若干汇总查询。"""

    axis_names: Tuple[str, ...]
    axis_values: Dict[str, Tuple[Any, ...]]
    points: Tuple[WhatIfPoint, ...]

    def __len__(self) -> int:
        return len(self.points)

    def _require_axis(self, axis: str) -> str:
        canon = canonical_axis_name(axis)
        if canon not in self.axis_names:
            raise ValueError(f"未知轴 {axis!r}（本网格的轴: {', '.join(self.axis_names)}）")
        return canon

    def find(self, params: Dict[str, Any]) -> WhatIfPoint:
        """按参数查唯一的点（可只给部分轴；支持 `ro.lmk.*` 写法）。

        - 给了不属于本网格的轴 → `ValueError`；
        - 没有点匹配 → `KeyError`；
        - 匹配到多个点（部分匹配不唯一）→ `ValueError`，提示补全剩余轴。
        """
        canon = {canonical_axis_name(k): v for k, v in params.items()}
        for name in canon:
            if name not in self.axis_names:
                raise ValueError(f"未知轴 {name!r}（本网格的轴: {', '.join(self.axis_names)}）")
        matched = [
            p for p in self.points if all(p.params.get(n) == v for n, v in canon.items())
        ]
        if not matched:
            raise KeyError(f"没有参数组合 {canon} 对应的点")
        if len(matched) > 1:
            rest = [n for n in self.axis_names if n not in canon]
            raise ValueError(
                f"参数 {canon} 匹配到 {len(matched)} 个点，请补全其余轴: {', '.join(rest)}"
            )
        return matched[0]

    def values(self, metric: str) -> List[Any]:
        """按 `points` 顺序列出各点的指标值（见 `metric_value`）。"""
        return [metric_value(p, metric) for p in self.points]

    def best(self, metric: str, *, minimize: bool = True) -> WhatIfPoint:
        """按数值指标找最优（最小 / 最大）的点；指标为 None 或非数值时 `ValueError`（并列取先出现的点）。"""
        best_point: Optional[WhatIfPoint] = None
        best_val: Optional[float] = None
        for p in self.points:
            v = metric_value(p, metric)
            if v is None:
                raise ValueError(
                    f"指标 {metric!r} 在该点为 None（如无 kill 时 first_kill_step），无法比较"
                )
            num = _numeric(v, metric)
            if best_val is None or (num < best_val if minimize else num > best_val):
                best_val = num
                best_point = p
        assert best_point is not None
        return best_point

    def marginal(self, axis: str, metric: str) -> Dict[Any, float]:
        """单轴主效应：该轴每个取值下指标的算术均值（在其余所有轴的取值上平均）。"""
        canon = self._require_axis(axis)
        buckets: Dict[Any, List[float]] = {v: [] for v in self.axis_values[canon]}
        for p in self.points:
            buckets[p.params[canon]].append(_numeric(metric_value(p, metric), metric))
        return {v: (sum(vals) / len(vals) if vals else 0.0) for v, vals in buckets.items()}

    def pivot(self, axis_a: str, axis_b: str, metric: str) -> Dict[Tuple[Any, Any], float]:
        """两轴交互表：`(axis_a 取值, axis_b 取值) → 指标均值`（按 `axis_values` 的顺序展开）。"""
        ca = self._require_axis(axis_a)
        cb = self._require_axis(axis_b)
        if ca == cb:
            raise ValueError("pivot 需要两个不同的轴")
        cells: Dict[Tuple[Any, Any], List[float]] = {}
        for p in self.points:
            key = (p.params[ca], p.params[cb])
            cells.setdefault(key, []).append(_numeric(metric_value(p, metric), metric))
        out: Dict[Tuple[Any, Any], float] = {}
        for va in self.axis_values[ca]:
            for vb in self.axis_values[cb]:
                vals = cells.get((va, vb), [])
                out[(va, vb)] = sum(vals) / len(vals) if vals else 0.0
        return out

    def pivot3(
        self, axis_a: str, axis_b: str, axis_c: str, metric: str
    ) -> Dict[Tuple[Any, Any, Any], float]:
        """三轴交叉表：`(a 取值, b 取值, c 取值) → 指标均值`（其余轴取均值；键按 `axis_values` 顺序展开）。"""
        ca = self._require_axis(axis_a)
        cb = self._require_axis(axis_b)
        cc = self._require_axis(axis_c)
        if len({ca, cb, cc}) != 3:
            raise ValueError("pivot3 需要三个不同的轴")
        cells: Dict[Tuple[Any, Any, Any], List[float]] = {}
        for p in self.points:
            key = (p.params[ca], p.params[cb], p.params[cc])
            cells.setdefault(key, []).append(_numeric(metric_value(p, metric), metric))
        out: Dict[Tuple[Any, Any, Any], float] = {}
        for va in self.axis_values[ca]:
            for vb in self.axis_values[cb]:
                for vc in self.axis_values[cc]:
                    vals = cells.get((va, vb, vc), [])
                    out[(va, vb, vc)] = sum(vals) / len(vals) if vals else 0.0
        return out

    def score(
        self,
        weights: Mapping[str, float],
        *,
        maximize: Sequence[str] = (),
    ) -> List[Tuple[WhatIfPoint, float]]:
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
        if not self.points:
            return []
        raw: Dict[str, List[float]] = {}
        for name in names:
            vals: List[float] = []
            for p in self.points:
                v = metric_value(p, name)
                if v is None:
                    raise ValueError(f"指标 {name!r} 在该点为 None，无法评分")
                vals.append(_numeric(v, name))
            raw[name] = vals
        lo = {n: min(vs) for n, vs in raw.items()}
        hi = {n: max(vs) for n, vs in raw.items()}
        out: List[Tuple[WhatIfPoint, float]] = []
        for i, p in enumerate(self.points):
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

    def rows(self, metrics: Sequence[str]) -> List[Dict[str, Any]]:
        """展开成表格行：每行 = 各轴取值 + 指定指标（按 `points` 顺序）。"""
        out: List[Dict[str, Any]] = []
        for p in self.points:
            row: Dict[str, Any] = dict(p.params)
            for m in metrics:
                row[m] = metric_value(p, m)
            out.append(row)
        return out


def run_grid(
    base: SimConfig,
    processes_factory: Callable[[], Iterable[SimProcess]],
    steps: Iterable[Tuple[int, int]],
    axes: Dict[str, Sequence[Any]],
    *,
    free_kb: Optional[int] = None,
    max_points: int = DEFAULT_MAX_POINTS,
) -> WhatIfResult:
    """对 `axes` 的笛卡尔积逐点回放 `MemorySimulator`，返回 `WhatIfResult`。

    - `processes_factory`：每个点调用一次，返回该次回放用的全新 `SimProcess` 列表（进程会被仿真改写，
      不能跨点复用同一个对象）；
    - `steps`：`(ts_ms, alloc_kb)` 序列（与 `MemorySimulator.run` 同序），先物化成 list 供每个点复用；
    - `free_kb`：透传给 `MemorySimulator`（None = 按 `mem_total_kb - 进程驻留` 计算）；
    - `max_points`：点数上限（防止轴/取值过多把 CI 拖垮）。
    """
    if not axes:
        raise ValueError("axes 不能为空（至少给一个参数轴）")
    if max_points < 1:
        raise ValueError("max_points 必须 >= 1")
    canonical_axes: Dict[str, Tuple[str, str]] = {}
    axis_values: Dict[str, Tuple[Any, ...]] = {}
    for raw_name, raw_values in axes.items():
        canon = canonical_axis_name(raw_name)
        if canon in canonical_axes:
            raise ValueError(f"轴名归一后重复: {raw_name!r} 与已有轴都指向 {canon}")
        values = tuple(raw_values)
        if not values:
            raise ValueError(f"轴 {raw_name!r} 的取值不能为空")
        canonical_axes[canon] = normalize_axis(raw_name)
        axis_values[canon] = values
    kinds = {kind for kind, _field in canonical_axes.values()}
    if "lmkd" in kinds and base.lmkd is None:
        raise ValueError("lmkd.* / ro.lmk.* 轴需要 base 配置已设置 lmkd（LmkdConfig）")
    if "backpressure" in kinds and base.psi_backpressure is None:
        raise ValueError(
            "backpressure.* 轴需要 base 配置已设置 psi_backpressure（PsiBackpressureConfig）"
        )
    if "swap_cost" in kinds and base.swap_cost is None:
        raise ValueError("swap_cost.* 轴需要 base 配置已设置 swap_cost（SwapCostConfig）")
    if "swap_in" in kinds and base.swap_in is None:
        raise ValueError("swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）")
    axis_names = tuple(canonical_axes)
    total = 1
    for vals in axis_values.values():
        total *= len(vals)
    if total > max_points:
        raise ValueError(f"参数网格共 {total} 个点，超过 max_points={max_points}")
    step_list = [(int(ts_ms), int(alloc_kb)) for ts_ms, alloc_kb in steps]
    points: List[WhatIfPoint] = []
    for combo in itertools.product(*(axis_values[n] for n in axis_names)):
        params = dict(zip(axis_names, combo))
        try:
            cfg = make_config(base, params)
            sim = MemorySimulator(cfg, processes_factory(), free_kb=free_kb)
            sim.run(step_list)
        except ValueError as exc:
            raise ValueError(f"参数组合 {_format_params(params)} 非法: {exc}") from exc
        kill_steps = tuple(
            idx + 1 for idx, result in enumerate(sim.history) if result.kills
        )
        points.append(
            WhatIfPoint(params=params, summary=sim.summary(), kill_steps=kill_steps)
        )
    return WhatIfResult(axis_names=axis_names, axis_values=axis_values, points=tuple(points))
