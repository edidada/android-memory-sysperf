"""cgroup v2 限额调参 what-if 扫描（`memory.high` / `memory.max` / 共享 zram 上限 / 压缩比 → 指标表 / 主效应 / 交互表 / 帕累托前沿）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.3 节。

`memcg.py` 只能一次回放一个给定限额（走查 M/N 手算）；真机调优时更常问的是「这组限额换一个取值会怎样」：
给后台组的 `memory.high` 设 1 000 还是 1 600？共享 zram 上限从 0 加到 1 000 能不能把那 3 步节流换成 1 步换出？
`memory.max` 卡在 1 300 会不会换来一次组内 OOM kill，还是留到 1 600 让它只节流不杀？本模块把这类问题做成
可单测的笛卡尔积扫描（内核仍是 `MemcgSimulator`，`run_memcg_grid` 逐点新建成员账本后回放同一 `steps`）：

- 轴（axis）是「参数名 → 取值序列」，支持两种写法：
  - `memcg.<MemcgConfig 字段>`：共享配置的标量数值字段 `zram_limit_kb / compress_ratio / kill_adj`
    （`psi` 嵌套配置与 bool 字段 `kill_heaviest` 不是轴）；
  - `group.<组名>.<字段>`：某个组的限额字段 `high_kb`（`memory.high`）或 `max_kb`（`memory.max`）；
    组名必须出现在 `base_groups` 里，否则 `ValueError`。
- `run_memcg_grid(base_groups, members_factory, steps, axes, *, config=None, free_kb=0, max_points=256)` 对每个组合：
  `apply_axes`（frozen `replace`，不改原对象）→ `members_factory()` 新建一份 `MemcgMember`（成员账本会被仿真改写，
  不能跨点复用）→ `MemcgSimulator(...).run(steps)` → 把 `summary()` 扁平化成指标字典（`flatten_memcg_summary`）并
  补一个派生指标 `free_floor_kb`（全程宿主空闲最低点 = `min(r.free_kb)`），同时记录出现组内 OOM kill 的步序号；
- `MemcgWhatIfPoint` 的指标命名：
  - 顶层：`steps / free_kb / zram_used_kb / zram_peak_kb / free_floor_kb`；
  - 每组：`group.<组名>.<字段>`（`usage_kb / peak_usage_kb / high_events / max_events / oom_events / oom_kills /
    throttled_steps / reclaimed_file_kb / swapped_kb / psi_some_avg10 / psi_full_avg10 / psi_peak_some_avg10 /
    psi_peak_full_avg10 / killed_pids`）；
  - 跨组汇总：`oom_kills_total / throttled_steps_total / reclaimed_file_kb_total / swapped_kb_total`；
  - 派生：`first_oom_kill_step`（首次组内 OOM kill 的 1-based 步号，没有则 None）/ `oom_kill_steps`（发生 kill 的步数）；
- `MemcgWhatIfResult` 提供 `find` / `values` / `best` / `marginal`（单轴均值 = 主效应）/ `pivot`（两轴交叉表 = 交互）/
  `pivot3`（三轴交叉表）/ `pareto`（多指标帕累托前沿，可把个别指标标 `maximize`）/ `score`（多指标 min–max 归一化
  加权评分排名）/ `rows`（表格行）。

约束（都会抛 `ValueError`，信息里带出错的轴或组合）：
- `axes` 不能为空；每个轴的取值不能为空；轴名归一后不能重复；总点数不能超过 `max_points`（默认 256）；
- 轴名无法识别、`MemcgConfig` / `MemcgGroupConfig` 字段名不认识、组名不在 `base_groups` 里；
- 某个组合本身非法（如 `group.bg.high_kb=-1`、`memcg.compress_ratio=1.0`、`memcg.kill_adj=1200`）时，异常信息以
  `参数组合 {...} 非法:` 开头，保留原始 `ValueError` 说明作为 `__cause__`。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, fields, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
    MemcgSimulator,
)

MEMCG_AXIS_PREFIX = "memcg."
GROUP_AXIS_PREFIX = "group."

# MemcgConfig 中可作为轴的标量数值字段（排除 bool 与嵌套的 psi 配置）
MEMCG_CONFIG_FIELDS = frozenset(
    f.name
    for f in fields(MemcgConfig)
    if not isinstance(f.default, bool) and isinstance(f.default, (int, float))
)
# MemcgGroupConfig 中可作为轴的字段（组名不是轴）
GROUP_FIELDS = frozenset(f.name for f in fields(MemcgGroupConfig) if f.name != "name")

# 派生指标（不在扁平化 summary 里）
DERIVED_METRICS = ("first_oom_kill_step", "oom_kill_steps")

DEFAULT_MAX_POINTS = 256


def parse_axis(name: str) -> Tuple[str, str, str]:
    """解析轴名，返回 `(kind, group, field)`。

    - `memcg.<字段>` → `("memcg", "", <MemcgConfig 标量数值字段>)`（`zram_limit_kb / compress_ratio / kill_adj`）；
    - `group.<组名>.<字段>` → `("group", <组名>, <high_kb|max_kb>)`；
    - 其他写法 → `ValueError`。
    """
    if not isinstance(name, str) or not name:
        raise ValueError(f"轴名必须是非空字符串，收到 {name!r}")
    if name.startswith(MEMCG_AXIS_PREFIX):
        field = name[len(MEMCG_AXIS_PREFIX):]
        if field not in MEMCG_CONFIG_FIELDS:
            raise ValueError(f"未知的 MemcgConfig 轴字段: {name}")
        return "memcg", "", field
    if name.startswith(GROUP_AXIS_PREFIX):
        rest = name[len(GROUP_AXIS_PREFIX):]
        group, sep, field = rest.rpartition(".")
        if not sep or not group or field not in GROUP_FIELDS:
            raise ValueError(
                f"未知的 MemcgGroupConfig 轴: {name}（写法 group.<组名>.high_kb 或 group.<组名>.max_kb）"
            )
        return "group", group, field
    raise ValueError(
        f"无法识别的轴名 {name!r}（支持 memcg.<MemcgConfig 字段>、group.<组名>.high_kb|max_kb）"
    )


def canonical_axis_name(name: str) -> str:
    """轴名的规范写法：`memcg.<字段>` 或 `group.<组名>.<字段>`。"""
    kind, group, field = parse_axis(name)
    if kind == "memcg":
        return f"{MEMCG_AXIS_PREFIX}{field}"
    return f"{GROUP_AXIS_PREFIX}{group}.{field}"


def apply_axes(
    groups: Sequence[MemcgGroupConfig],
    config: MemcgConfig,
    params: Mapping[str, Any],
) -> Tuple[Tuple[MemcgGroupConfig, ...], MemcgConfig]:
    """按 `params`（轴名 → 值）替换组限额与全局配置，返回新的 `(groups, config)`，原对象不被修改。

    - `memcg.*` 轴写进 `MemcgConfig`（`dataclasses.replace`，构造校验立即触发：`zram_limit_kb < 0`、
      `compress_ratio <= 1`（含 NaN）、`kill_adj` 越界都会 `ValueError`）；
    - `group.<组名>.*` 轴只替换该组的 `MemcgGroupConfig`（`high_kb / max_kb` 为负 → `ValueError`）；
      组名不在 `groups` 里 → `ValueError`。
    """
    base_names = [g.name for g in groups]
    memcg_updates: Dict[str, Any] = {}
    group_updates: Dict[str, Dict[str, Any]] = {}
    for name, value in params.items():
        kind, group, field = parse_axis(name)
        if kind == "memcg":
            memcg_updates[field] = value
        else:
            if group not in base_names:
                raise ValueError(f"未知的组: {group!r}（可用的组: {', '.join(base_names)}）")
            group_updates.setdefault(group, {})[field] = value
    cfg = config
    if memcg_updates:
        cfg = replace(cfg, **memcg_updates)
    out: List[MemcgGroupConfig] = []
    for g in groups:
        updates = group_updates.get(g.name)
        out.append(replace(g, **updates) if updates else g)
    return tuple(out), cfg


def flatten_memcg_summary(summary: Mapping[str, Any]) -> Dict[str, Any]:
    """把 `MemcgSimulator.summary()` 扁平化成 `指标名 → 值` 字典，供 what-if 查询 / 评分 / 帕累托使用。

    - 顶层：`steps / free_kb / zram_used_kb / zram_peak_kb`；
    - 每组：`group.<组名>.<summary 里该组的每个键>`（`killed_pids` 拷贝成新 list）；
    - 跨组汇总：`oom_kills_total / throttled_steps_total / reclaimed_file_kb_total / swapped_kb_total`。
    """
    flat: Dict[str, Any] = {
        "steps": summary["steps"],
        "free_kb": summary["free_kb"],
        "zram_used_kb": summary["zram_used_kb"],
        "zram_peak_kb": summary["zram_peak_kb"],
    }
    oom_kills_total = 0
    throttled_total = 0
    reclaimed_total = 0
    swapped_total = 0
    for name, g in summary["groups"].items():
        oom_kills_total += g["oom_kills"]
        throttled_total += g["throttled_steps"]
        reclaimed_total += g["reclaimed_file_kb"]
        swapped_total += g["swapped_kb"]
        for key, value in g.items():
            flat[f"group.{name}.{key}"] = list(value) if key == "killed_pids" else value
    flat["oom_kills_total"] = oom_kills_total
    flat["throttled_steps_total"] = throttled_total
    flat["reclaimed_file_kb_total"] = reclaimed_total
    flat["swapped_kb_total"] = swapped_total
    return flat


@dataclass(frozen=True)
class MemcgWhatIfPoint:
    """网格里的一个限额参数组合及其回放结果。"""

    params: Dict[str, Any]  # 规范轴名 → 本点取值
    summary: Dict[str, Any]  # 扁平化指标（flatten_memcg_summary）+ free_floor_kb
    kill_steps: Tuple[int, ...] = ()  # 出现组内 OOM kill 的步序号（1-based）

    @property
    def first_oom_kill_step(self) -> Optional[int]:
        """首次出现组内 OOM kill 的步序号（1-based）；整段回放没有 kill 为 None。"""
        return self.kill_steps[0] if self.kill_steps else None


def metric_value(point: MemcgWhatIfPoint, name: str) -> Any:
    """取指标值：扁平化 summary 字段（含 `group.<组>.<字段>` / `*_total` / `free_floor_kb`），
    或派生指标 `first_oom_kill_step` / `oom_kill_steps`（出现 kill 的步数）。"""
    if name == "first_oom_kill_step":
        return point.first_oom_kill_step
    if name == "oom_kill_steps":
        return len(point.kill_steps)
    if name in point.summary:
        return point.summary[name]
    raise ValueError(
        f"未知指标 {name!r}（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )


def _numeric(value: Any, metric: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"指标 {metric!r} 不是数值: {value!r}")
    return float(value)


def _format_params(params: Dict[str, Any]) -> str:
    return "{" + ", ".join(f"{k}={v!r}" for k, v in params.items()) + "}"


@dataclass(frozen=True)
class MemcgWhatIfResult:
    """`run_memcg_grid` 的返回值：轴定义 + 每个组合的点 + 若干汇总查询。"""

    axis_names: Tuple[str, ...]
    axis_values: Dict[str, Tuple[Any, ...]]
    points: Tuple[MemcgWhatIfPoint, ...]

    def __len__(self) -> int:
        return len(self.points)

    def _require_axis(self, axis: str) -> str:
        canon = canonical_axis_name(axis)
        if canon not in self.axis_names:
            raise ValueError(f"未知轴 {axis!r}（本网格的轴: {', '.join(self.axis_names)}）")
        return canon

    def find(self, params: Mapping[str, Any]) -> MemcgWhatIfPoint:
        """按参数查唯一的点（可只给部分轴）。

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

    def best(self, metric: str, *, minimize: bool = True) -> MemcgWhatIfPoint:
        """按数值指标找最优（最小 / 最大）的点；指标为 None 或非数值时 `ValueError`（并列取先出现的点）。"""
        best_point: Optional[MemcgWhatIfPoint] = None
        best_val: Optional[float] = None
        for p in self.points:
            v = metric_value(p, metric)
            if v is None:
                raise ValueError(
                    f"指标 {metric!r} 在该点为 None（如无 kill 时 first_oom_kill_step），无法比较"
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

    def pareto(
        self, metrics: Sequence[str], *, maximize: Sequence[str] = ()
    ) -> List[MemcgWhatIfPoint]:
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
        for p in self.points:
            vec: List[float] = []
            for m in metrics:
                v = metric_value(p, m)
                if v is None:
                    raise ValueError(f"指标 {m!r} 在该点为 None，无法比较")
                num = _numeric(v, m)
                vec.append(-num if m in max_set else num)
            vectors.append(tuple(vec))
        front: List[MemcgWhatIfPoint] = []
        for i, p in enumerate(self.points):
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
        self,
        weights: Mapping[str, float],
        *,
        maximize: Sequence[str] = (),
    ) -> List[Tuple[MemcgWhatIfPoint, float]]:
        """多指标加权评分：每个指标先在网格内做 min–max 归一化到 `[0, 1]`，再按 `weights` 加权求和。

        - 默认所有指标「越小越好」：`norm = (x − min) / (max − min)`；列在 `maximize` 里的指标
          「越大越好」：`norm = (max − x) / (max − min)`；某指标在所有点上取值相同（`max == min`）→ `norm = 0.0`；
        - 得分越小越好：`score = round(Σ weight × norm, 6)`；返回 `[(point, score), ...]`，按 score 升序
          （稳定排序，并列保持网格顺序）；
        - 校验：`weights` 为空、权重非数值 / 为负、`maximize` 含不在 `weights` 里的指标、指标未知或指标在
          某点为 `None`（如无 kill 时的 `first_oom_kill_step`）→ `ValueError`。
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
        out: List[Tuple[MemcgWhatIfPoint, float]] = []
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


def run_memcg_grid(
    base_groups: Sequence[MemcgGroupConfig],
    members_factory: Callable[[], Iterable[MemcgMember]],
    steps: Iterable[Tuple[int, Sequence[MemcgCharge]]],
    axes: Mapping[str, Sequence[Any]],
    *,
    config: Optional[MemcgConfig] = None,
    free_kb: int = 0,
    max_points: int = DEFAULT_MAX_POINTS,
) -> MemcgWhatIfResult:
    """对 `axes` 的笛卡尔积逐点回放 `MemcgSimulator`，返回 `MemcgWhatIfResult`。

    - `base_groups`：基准组限额（每个点由 `apply_axes` 在其上替换，不被修改）；
    - `members_factory`：每个点调用一次，返回该次回放用的全新 `MemcgMember` 列表（成员账本会被仿真改写，
      不能跨点复用同一个对象）；
    - `steps`：`(ts_ms, charges)` 序列（与 `MemcgSimulator.run` 同序），先物化成 list 供每个点复用
      （`MemcgCharge` 是 frozen 的，可安全共享）；
    - `config`：基准 `MemcgConfig`（None = 默认配置）；`free_kb`：初始宿主空闲（透传）；
    - `max_points`：点数上限（防止轴 / 取值过多把 CI 拖垮）。
    """
    if not axes:
        raise ValueError("axes 不能为空（至少给一个参数轴）")
    if max_points < 1:
        raise ValueError("max_points 必须 >= 1")
    base_config = config if config is not None else MemcgConfig()
    base_names = [g.name for g in base_groups]
    canonical_axes: Dict[str, Tuple[str, str, str]] = {}
    axis_values: Dict[str, Tuple[Any, ...]] = {}
    for raw_name, raw_values in axes.items():
        canon = canonical_axis_name(raw_name)
        if canon in canonical_axes:
            raise ValueError(f"轴名归一后重复: {raw_name!r} 与已有轴都指向 {canon}")
        parsed = parse_axis(raw_name)
        if parsed[0] == "group" and parsed[1] not in base_names:
            raise ValueError(
                f"未知的组: {parsed[1]!r}（可用的组: {', '.join(base_names)}）"
            )
        values = tuple(raw_values)
        if not values:
            raise ValueError(f"轴 {raw_name!r} 的取值不能为空")
        canonical_axes[canon] = parsed
        axis_values[canon] = values
    axis_names = tuple(canonical_axes)
    total = 1
    for vals in axis_values.values():
        total *= len(vals)
    if total > max_points:
        raise ValueError(f"参数网格共 {total} 个点，超过 max_points={max_points}")
    step_list = [(int(ts_ms), list(charges)) for ts_ms, charges in steps]
    points: List[MemcgWhatIfPoint] = []
    for combo in itertools.product(*(axis_values[n] for n in axis_names)):
        params = dict(zip(axis_names, combo))
        try:
            groups, cfg = apply_axes(base_groups, base_config, params)
            sim = MemcgSimulator(groups, members_factory(), config=cfg, free_kb=free_kb)
            sim.run(step_list)
        except ValueError as exc:
            raise ValueError(f"参数组合 {_format_params(params)} 非法: {exc}") from exc
        flat = flatten_memcg_summary(sim.summary())
        flat["free_floor_kb"] = min(
            (r.free_kb for r in sim.history), default=sim.free_kb
        )
        kill_steps = tuple(
            idx + 1
            for idx, result in enumerate(sim.history)
            if any(g.oom_killed is not None for g in result.groups)
        )
        points.append(
            MemcgWhatIfPoint(params=params, summary=flat, kill_steps=kill_steps)
        )
    return MemcgWhatIfResult(
        axis_names=axis_names, axis_values=axis_values, points=tuple(points)
    )
