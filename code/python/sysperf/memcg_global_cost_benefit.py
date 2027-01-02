"""整机联动层的代价-收益预设扫描：`link.low_kb` × `link.protect_low`（可选追加整机换出代价轴 `link.compress_ms_per_mb` /
`link.swap_cost_some_per_mb`、7.28 追加的非线性 zram 轴 `link.zram_compress.<字段>` / `group.<组名>.compressibility`
与 7.31 追加的 LMKD 兜底轴 `link.lmkd.min_adj` / `link.lmkd.kill_timeout_ms` / `link.lmkd.kill_heaviest`）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.10 节（4.4 / 4.7 的组内代价-收益账本 + 4.9 的整机联动层）、
4.13 节与 4.16 节（7.31 LMKD 兜底轴）。

4.9 的 `memcg_global_whatif` 能回答「整机 low 水位 / 保护开关 / 某组 low 换一个取值会怎样」，但把整机回收量
直接当收益看会漏掉**代价**：整机换出的每一 kB 匿名页都要 zram 压缩（CPU 耗时 `compress_ms`）并把整机 some
推高（`swap_cost_some`，4.8 起 `GlobalLinkConfig` 有这两个系数，默认 0.0 = 不计代价）。本模块在
`run_memcg_global_grid`（4.9）之上做一层「代价-收益预设」：

- 固定 2 个轴：`link.low_kb`（整机 low 水位：越高越想补满、换出越多）× `link.protect_low`（整机回收是否遵守
  各组 `memory.low`：保护开 = 不牺牲受保护组，代价是可用供体更少、`free` 补得更低）；
- 可选追加 2 条代价轴：`link.compress_ms_per_mb`（换出压缩 CPU 耗时系数，只改 `compress_ms` 账本、不改回收行为）、
  `link.swap_cost_some_per_mb`（换出 some 代价系数，经 `sys_psi.add_some` 真正改写整机 some 与峰值）；
- 7.28 可选追加 4 条非线性轴（与 `memcg_global_whatif` 的 4.12 同一套轴写法）：`link.zram_compress.compress_ms_per_mb` /
  `link.zram_compress.incompressible_ms_per_mb` / `link.zram_compress.some_per_compress_ms`（要求基准 `link.zram_compress`
  非 None）与 `group.<compressibility_group>.compressibility`（要求同时给 `compressibility_group`）；轴顺序固定追加在
  两条线性代价轴之后；
- 7.31 可选追加 3 条 LMKD 兜底轴（与 `memcg_global_whatif` 的 4.15 同一套轴写法）：`lmkd_min_adj` →
  `link.lmkd.min_adj`、`lmkd_kill_timeout_ms` → `link.lmkd.kill_timeout_ms`、`lmkd_kill_heaviest` →
  `link.lmkd.kill_heaviest`（都是 `None` = 不扫；三条都要求基准 `link.lmkd` 非 None，否则网格首个点报
  `参数组合 {...} 非法: link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`）；换出的 `LinkLmkdConfig`
  走 `validate_link_lmkd_config`（`min_adj ∈ [0, 1000]` / `kill_timeout_ms >= 0` / `kill_heaviest` bool）；
  轴顺序固定追加在 `group.<compressibility_group>.compressibility` 之后；
- 每个网格点展开成一行 `MemcgGlobalCostBenefitRow`：
  - 收益侧：`free_floor_kb`（全程宿主空闲最低点，**越高越好**）/ `under_min_steps`（整机回收后仍低于整机 min 的
    步数）/ `under_min_peak_kb`（最深的缺口 kB）/ `protected_steps_total`（受保护组的「组·步」数 = 保护买到了多少）；
  - 回收量：`reclaimed_file_kb`（整机收回文件页 kB）/ `swapped_kb`（整机换出原始匿名页 kB）与派生
    `total_reclaimed_kb = reclaimed_file_kb + swapped_kb`；
  - 代价侧：`compress_ms`（整机换出压缩 CPU 耗时 ms）/ `swap_cost_some`（整机换出叠加 some 的增量合计）/
    `zram_peak_kb`（共享 zram 峰值）/ `donor_steps_total`（各组被整机回收动过的步数合计）/ `sys_psi_*` 四项；
    `zram_compress_ms` / `zram_compress_cost_some`（7.26：非线性 zram 压缩耗时 ms 与对应 some 增量百分点；
    只有 `link.zram_compress` 已配置时才非 0；7.27 起两键进默认 `PARETO_METRICS`；7.28 起可由
    `link.zram_compress.*` / `group.<组名>.compressibility` 扫描轴驱动）；
  - 轴快照：`compress_ms_per_mb` / `swap_cost_some_per_mb`（没扫该轴时取 `base link` 的值）与 7.28 加的
    `zram_compress_ms_per_mb` / `zram_compress_incompressible_ms_per_mb` / `zram_compress_some_per_compress_ms`
    （未配 `link.zram_compress` 时为 `None`，配了没扫则取 base 值）/ `group_compressibility`（未指定
    `compressibility_group` 时为 `None`，指定了没扫则取该组 base 值）；
  - LMKD 兜底账本（7.31，取自扁平化 summary）：`lmkd_kills`（累计击杀成员数，代价）/ `lmkd_blocked_steps`
    （被冷却挡住或没候选的步数，代价）/ `lmkd_blocked_kill_timeout` 与 `lmkd_blocked_no_victim`（按原因分列，
    两者之和 = `lmkd_blocked_steps`）；未配 `link.lmkd` 时四键全 0。四键进 `_row_summary`，可直接用于
    `pareto(metrics=...)` / `score(weights=...)`（7.31 不改默认 `PARETO_METRICS` 6 键，见下）；
  - 轴快照（7.31 追加）：`lmkd_min_adj` / `lmkd_kill_timeout_ms` / `lmkd_kill_heaviest`（未配 `link.lmkd` 时为
    `None`，配了没扫则取 base `link.lmkd` 的值）；
  - LMKD 击杀明细（7.32，行级非标量字段，**不进 `_row_summary`**，所以不能当 `pareto / score` 指标）：`lmkd_killed_pids`
    （按击杀顺序的 pid 元组）/ `lmkd_blocked_reason_counts`（阻断原因**原字典**，只含真实出现过的原因、不补 0）/
    `lmkd_kill_records`（该行全部 `GlobalLinkKill` 记录，按步序 + 击杀序）；未配 `link.lmkd` 或没杀没被挡时恒
    `()` / `{}` / `()`（取自 `grid.points[i]` 的同名点级明细字段，见 `memcg_global_whatif` 4.17 节）；
- `MemcgGlobalCostBenefitReport` 提供 `find(low_kb, protect_low, *, compress_ms_per_mb=None, swap_cost_some_per_mb=None,
  zram_compress_ms_per_mb=None, zram_compress_incompressible_ms_per_mb=None, zram_compress_some_per_compress_ms=None,
  group_compressibility=None, lmkd_min_adj=None, lmkd_kill_timeout_ms=None, lmkd_kill_heaviest=None)`、
  `pareto(metrics=PARETO_METRICS, maximize=())`、`score(weights, maximize=())`、`detail_rows()`（7.32：按行顺序把
  轴快照 `_row_view(row).params` 与 LMKD 明细展开成可 JSON 化的表格行：`{**行参数, lmkd_kills, lmkd_blocked_steps,
  lmkd_killed_pids（list 副本）, lmkd_blocked_reason_counts（dict 副本）, lmkd_kill_records（kill_record_dict 列表）}`）
  与 `grid`（底层 `MemcgGlobalWhatIfResult`，可继续做 `marginal / pivot / pivot_n` 与 7.32 的
  `killed_pids / blocked_reason_counts / kill_records / detail_rows`）；`pareto / score` 委托公共查询层
  `whatif_query.py`（与 `lmkd_whatif` / `memcg_whatif` / `memcg_cost_benefit` 同一份实现，报错文案一致）；
- 7.33 跨点汇总视图（闭合 7.32 报告遗留「明细缺跨点汇总视图」）——报告新增 `kills_by_pid()` / `kill_timeline()`：
  取自 `rows[*].lmkd_kill_records`、委托 `memcg_global_whatif.aggregate_kills_by_pid / aggregate_kill_timeline`
  （与 `grid.kills_by_pid() / grid.kill_timeline()` 逐字段一致，行 ↔ 点 1:1）：按 pid 聚合返回
  `pid → {pid, name, group, oom_score_adj, kills, freed_kb_total, ts_ms}`（键序 `KILLS_BY_PID_KEYS`，pid 按网格里首次
  被杀的先后，`kills` = 跨行被杀的次数 = 杀过它的行数，`ts_ms` = 每次击杀时间戳元组）；时间轴返回按 `ts_ms` 升序的
  `[{ts_ms, kills, freed_kb_total, pids, points}]`（键序 `KILL_TIMELINE_KEYS`，`pids` 去重保序、`points` = 该 ts 上
  有击杀的网格点数）；没有任何击杀时 `{}` / `[]`；`_row_summary` / `PARETO_METRICS` / `OPTIONAL_AXES` /
  `detail_rows()` 与 7.29 ~ 7.32 的既有口径全部不变。
- 7.34 跨点视图的子网格过滤与按点归属（闭合 7.33 报告遗留「无按参数过滤子网格视图 / 视图不记哪个点杀的」）——
  报告新增两个方法：
  - `subset(*, low_kb=None, protect_low=None, compress_ms_per_mb=None, swap_cost_some_per_mb=None,
    zram_compress_ms_per_mb=None, zram_compress_incompressible_ms_per_mb=None, zram_compress_some_per_compress_ms=None,
    group_compressibility=None, lmkd_min_adj=None, lmkd_kill_timeout_ms=None, lmkd_kill_heaviest=None)`：`None` = 不限制
    该轴；非 `None` 的字段经 `REPORT_FIELD_AXES`（`group_compressibility` 另按 `compressibility_group` 拼
    `group.<组名>.compressibility`）映射成底层网格轴名 → 委托 `self.grid.subset(grid_criteria)` 得到子网格 →
    返回**新的** `MemcgGlobalCostBenefitReport`（`rows` 只留匹配 `wanted` 字段的行、`grid` = 子网格、各轴元组属性
    收窄为子网格里出现过的取值（未扫的轴保持原空元组）；`compressibility_group` 不变；原报告不被修改）。
    报错都是 `ValueError`：没有任何轴条件（`subset 至少需要一个轴条件`）、`group_compressibility` 过滤但本次扫描没指定
    `compressibility_group`（`group_compressibility 过滤需要本次扫描指定了 compressibility_group`）、
    过滤的轴本次没有扫（`本次扫描没有扫轴 '...'（已扫轴: ...）`）、取值不在该轴取值序列里 / 过滤后没有行（委托
    `grid.subset`，文案同 4.19 的 `select_subgrid`）；`find / pareto / score / detail_rows / axis_names` 在子报告上
    照常可用；
  - `kill_attribution()`：逐条 LMKD 击杀的按点归属明细——按 `rows` 顺序 + 行内击杀顺序，每行
    `{**_row_view(row).params, **kill_record_dict(kill)}`（键序 = 11 个行参数快照 → `KILL_RECORD_KEYS`），没有任何
    击杀 → `[]`；每次返回全新的字典 / 列表；与 `grid.kill_attribution()`（点参数 → 击杀键）行数一致、行内容只差
    参数键集合。
- 7.35 阻断原因跨点分布视图（闭合 7.34 报告遗留「阻断原因 `lmkd_blocked_reason_counts` 无跨点合计 / 分布视图」）——
  报告新增两个方法（与 7.33 / 7.34 的跨点视图同构）：
  - `blocked_reasons()`：把全部行（= 全部网格点）的 `rows[*].lmkd_blocked_reason_counts` 按原因聚合，委托
    `memcg_global_whatif.aggregate_blocked_reasons`（与 `grid.blocked_reasons()` 逐字段一致，行 ↔ 点 1:1）：返回
    `原因 → {reason, steps, points, max_per_point, share}`（键序 = `BLOCKED_BY_REASON_KEYS`；原因按首次出现先后；
    `steps` = 跨行累计被挡次数、`points` = 出现过该原因的行数、`max_per_point` = 单行最大次数、`share` =
    `round(steps / 全部原因 steps 之和, 6)`）；没有任何阻断 → `{}`；
  - `blocked_reason_attribution()`：逐条（行 × 原因）的阻断归属明细——按 `rows` 顺序 + 行内原因首次出现顺序，
    每行 `{**_row_view(row).params, "reason", "blocked_steps"}`（键序 = 11 个行参数快照 → `BLOCKED_REASON_ROW_KEYS`），
    只出次数 > 0 的原因；没有任何阻断 → `[]`；每次返回全新的字典 / 列表；与 `grid.blocked_reason_attribution()`
    的 2 个归属键逐行一致（行内容只差参数键集合）；`_row_summary` / `PARETO_METRICS` / `OPTIONAL_AXES` /
    `detail_rows()` 与 7.29 ~ 7.34 的既有口径全部不变。
- 7.36 跨点视图导出（闭合 7.35 报告遗留「跨点视图无 JSON / CSV 导出」）——报告新增
  `export(kind, *, fmt="json", indent=2)`：把 5 张跨点视图（`kills_by_pid / kill_timeline / kill_attribution /
  blocked_reasons / blocked_reason_attribution`，即同名方法，取 `rows` 口径 = 行 ↔ 点 1:1）导出成文本——
  `fmt="json"` 为记录数组（元组 → 列表、原生类型与键序保留，默认 2 空格缩进、末尾 `\n`，空视图 `"[]\n"`）；
  `fmt="csv"` 为首行表头 + 每条记录一行（`\n` 换行、最少引号、`None → ""` / `bool → true|false` / tuple·list → `|`
  连接；三张固定口径视图用固定表头，两张归属明细按记录键首次出现顺序推导列 = 11 个行参数快照在前、归属键在后，
  空明细只剩归属尾键）。实现委托 `memcg_global_export.export_result_view`（纯标准库、只读、不写文件），与
  `grid.export(...)` 只在参数键集合上不同（行参数快照 vs 点参数）；`_row_summary` / `PARETO_METRICS` / `OPTIONAL_AXES` /
  `detail_rows()` 与 7.29 ~ 7.35 的既有口径全部不变。
- 7.37 跨点网格的区间 / 多取值切片（闭合 7.36 遗留「`subset` 只支持等值切片」）——报告新增
  `slice_grid(criteria=None, **kwargs)`：`criteria`（`行字段 → 切片条件` 映射）与关键字参数都可用（同名以其一
  后出现的为准），条件写法同 `memcg_global_whatif.MemcgGlobalWhatIfResult.slice_grid`——标量等值、多取值
  `list / tuple / set / frozenset`、`range`、`AxisWindow`（区间对象在 `memcg_global_slice` 模块）；11 个行字段
  `REPORT_SLICE_FIELDS`（`low_kb / protect_low / compress_ms_per_mb / swap_cost_some_per_mb / zram_compress_ms_per_mb /
  zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms / group_compressibility / lmkd_min_adj /
  lmkd_kill_timeout_ms / lmkd_kill_heaviest`）经 `REPORT_FIELD_AXES`（`group_compressibility` 另按
  `compressibility_group` 拼 `group.<组名>.compressibility`）映射成网格轴名 → 委托 `self.grid.slice_grid(grid_criteria)`
  → 返回**新的** `MemcgGlobalCostBenefitReport`（`rows` 用 `memcg_global_slice.spec_matches` 只留满足 `wanted` 的行、
  原行对象不可变直接复用；`grid` = 子网格；各轴元组属性收窄为子网格里出现过的取值；`compressibility_group` 不变；
  原报告不被修改）。报错都是 `ValueError`：没有任何条件（`slice_grid 至少需要一个轴条件`）、条件不是映射
  （`切片条件必须是 行字段 → 取值 映射`）、未知行字段（`未知的行字段 '...'（可用: ...）`）、`group_compressibility` 切片
  但本次扫描没指定 `compressibility_group`（`group_compressibility 切片需要本次扫描指定了 compressibility_group`）、
  切片轴本次没扫（`本次扫描没有扫轴 '...'（已扫轴: ...）`），以及 `grid.slice_grid` 的取值 / 区间 / 无匹配 / 过滤为空文案
  （见 knowledge/04 4.22）；`subset()` 等既有口径全部不变。
- 7.38 阻断原因 × 参数轴透视（闭合 7.37 报告遗留「阻断原因按参数列透视表未做」）——报告新增
  `blocked_reason_pivot(axes)`：委托 `self.grid.blocked_reason_pivot(axes)`（行 ↔ 点 1:1，与 `report.blocked_reasons()`
  的合计口径一致），`axes` 用 `report.axis_names` 的规范网格轴名（如 `["link.lmkd.kill_timeout_ms"]` /
  `["link.low_kb", "link.lmkd.kill_timeout_ms"]`），返回 `原因 → {轴取值元组 → 阻断次数合计}`（原因按首次出现先后、
  列按 axes 顺序 product 展开且每个原因对每列补 0、单元格 = 该列所有点该原因次数合计、空阻断 → `{}`；口径与报错见
  `memcg_global_reason_pivot.py` 与 knowledge/04 4.23）；子报告 `subset() / slice_grid()` 的 `grid` 已是子网格，
  透视自动只含子网格的列与阻断；既有口径全部不变。
- 7.39 阻断原因透视表导出（闭合 7.38 报告遗留「导出层不含 7.38 新增的透视」）——报告新增
  `export_blocked_reason_pivot(axes, *, fmt="json", indent=2)`：委托 `self.grid.export_blocked_reason_pivot(axes,
  fmt=fmt, indent=indent)`（`grid` 与 `rows` 1:1，行参数快照不影响透视口径），把 `report.blocked_reason_pivot(axes)`
  的表按「原因序 × 列序」摊平成记录 `{"reason": 原因, <轴名>: 取值, ..., "count": 计数}` 导出为 JSON 记录数组（空表
  `"[]\n"`、`indent` 默认 2）或 CSV（表头 `reason,<轴 1>,...,<轴 n>,count` + 每条记录一行，空表只剩表头）；表头与列名用
  规范网格轴名，`axes` 校验 / 报错与 `blocked_reason_pivot` 一致，`fmt` / `indent` 校验同 7.36 `export`；
  子报告 `subset() / slice_grid()` 上只含子网格的列与阻断；既有口径全部不变。
- 7.44 按行级数值指标排序取前 N 名（闭合 7.43 报告 §6 遗留「`filter_grid` 无排序 Top-N」）——报告新增
  `top_grid(metric, n, *, maximize=False)`：`metric` 取 `_row_summary` 的 21 个键之一（与 `pareto / score /
  filter_grid` 同一 `_view_metric` 口径；`first_under_min_step` / 明细字段报 `未知的 MemcgGlobalCostBenefitRow
  指标 '...'`），`n >= 1` 的 int、`maximize` 默认 `False`（越小越好）并与 `pareto / score` 同向；稳定排序（并列
  保持原行顺序）；返回**新的** `MemcgGlobalCostBenefitReport`：`rows` 与 `grid.points` 按**排名顺序** 1:1 逐 id
  复用、`grid.axis_values` 与各轴元组属性（`REPORT_FIELD_AXES` + 带组名 `group_compressibility`）按保留行收窄、
  `compressibility_group` 不变、原报告不被修改；`filter_grid` 之后可继续 `top_grid` 取头部；报错文案与
  `whatif_query.top_points` / `_view_metric` 一致（见 knowledge/04 4.29 节）。7.46 另有 `top_grid_multi(metrics, n, *, maximize=())`（多指标字典序 Top-N）与 `top_grid_by(group_by, metric, n, *, maximize=False)`（按轴分组每组 Top-N），见 knowledge/04 4.31 节。

注意 `PARETO_METRICS` 默认是 `under_min_peak_kb / compress_ms / swap_cost_some / zram_peak_kb / zram_compress_ms /
zram_compress_cost_some`（全部越小越好；7.27 把非线性两本账补进默认前沿——未配置 `link.zram_compress` 时它们恒 0.0、
不改变任何已有前沿结果）；7.31 的 `lmkd_kills / lmkd_blocked_steps` 不并进默认前沿（默认仍 6 键，与 4.12 / 4.13 口径
一致；要按「少杀进程 / 少被挡」筛前沿时显式传 `metrics=("under_min_peak_kb", "lmkd_kills", "lmkd_blocked_steps", ...)`）；
`free_floor_kb` 与 `protected_steps_total` 是「越大越好」的收益指标，做 `pareto / score`
时要放进 `maximize=`。所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from .memcg_global import GlobalLinkConfig, GlobalLinkKill
from .memcg_global_export import export_result_view
from .memcg_global_filter import (
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBetween,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricContains,
    MetricEndswith,
    MetricGroupAggregate,
    MetricGroupQuantile,
    MetricGroupWeighted,
    MetricGroupWeightedQuantile,
    MetricNeg,
    MetricNot,
    MetricQuantile,
    MetricRegex,
    MetricStartswith,
    MetricWeighted,
    MetricWhere,
    describe_filter,
    describe_where,
    filter_by_metrics,
    fold_constants,
    metric_matches,
    narrow_axis_values,
    normalize_filter,
    normalize_where,
    point_axis,
)
from .memcg_global_whatif import (
    MemcgGlobalWhatIfPoint,
    MemcgGlobalWhatIfResult,
    aggregate_blocked_reasons,
    aggregate_kill_timeline,
    aggregate_kills_by_pid,
    canonical_global_axis_name,
    kill_record_dict,
    run_memcg_global_grid,
)
from .memcg_global_slice import spec_matches
from .whatif_query import (
    pareto as pareto_query,
    score as score_query,
    top_points,
    top_points_by_group,
    top_points_multi,
)

DEFAULT_LOW_KB: Tuple[int, ...] = (400, 500, 600)
DEFAULT_PROTECT_LOW: Tuple[bool, ...] = (True, False)
DEFAULT_MAX_POINTS = 256

LOW_KB_AXIS = "link.low_kb"
PROTECT_LOW_AXIS = "link.protect_low"
COMPRESS_MS_AXIS = "link.compress_ms_per_mb"
SWAP_COST_SOME_AXIS = "link.swap_cost_some_per_mb"
# 7.28：非线性 zram 扫描轴（与 memcg_global_whatif 4.12 同一套轴写法）
ZRAM_COMPRESS_MS_AXIS = "link.zram_compress.compress_ms_per_mb"
ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS = "link.zram_compress.incompressible_ms_per_mb"
ZRAM_COMPRESS_SOME_AXIS = "link.zram_compress.some_per_compress_ms"
GROUP_COMPRESSIBILITY_AXIS_TEMPLATE = "group.{group}.compressibility"
# 7.31：LMKD 兜底扫描轴（与 memcg_global_whatif 4.15 同一套轴写法，要求基准 link.lmkd 非 None）
LMKD_MIN_ADJ_AXIS = "link.lmkd.min_adj"
LMKD_KILL_TIMEOUT_AXIS = "link.lmkd.kill_timeout_ms"
LMKD_KILL_HEAVIEST_AXIS = "link.lmkd.kill_heaviest"


def group_compressibility_axis(group: str) -> str:
    """`group.<组名>.compressibility` 轴名。"""
    return GROUP_COMPRESSIBILITY_AXIS_TEMPLATE.format(group=group)


# 默认帕累托指标：整机缺口（体验）+ 线性换出 CPU 耗时 + 线性换出 some 代价 + zram 峰值 + 非线性 zram 压缩耗时与
# some 代价（7.27 补入两本账并列的非线性两键），全部越小越好
PARETO_METRICS: Tuple[str, ...] = (
    "under_min_peak_kb",
    "compress_ms",
    "swap_cost_some",
    "zram_peak_kb",
    "zram_compress_ms",
    "zram_compress_cost_some",
)

# report.find 里按固定顺序补全的「可选轴」（7.28 加 4 条非线性轴快照，7.31 追加 3 条 LMKD 轴快照）
OPTIONAL_AXES: Tuple[str, ...] = (
    "compress_ms_per_mb",
    "swap_cost_some_per_mb",
    "zram_compress_ms_per_mb",
    "zram_compress_incompressible_ms_per_mb",
    "zram_compress_some_per_compress_ms",
    "group_compressibility",
    "lmkd_min_adj",
    "lmkd_kill_timeout_ms",
    "lmkd_kill_heaviest",
)

# 7.34：`MemcgGlobalCostBenefitReport.subset()` 的报告字段名 → 底层网格轴名映射
# （`group_compressibility` 不在表里：它按 `compressibility_group` 拼 `group.<组名>.compressibility`）
REPORT_FIELD_AXES: Dict[str, str] = {
    "low_kb": LOW_KB_AXIS,
    "protect_low": PROTECT_LOW_AXIS,
    "compress_ms_per_mb": COMPRESS_MS_AXIS,
    "swap_cost_some_per_mb": SWAP_COST_SOME_AXIS,
    "zram_compress_ms_per_mb": ZRAM_COMPRESS_MS_AXIS,
    "zram_compress_incompressible_ms_per_mb": ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS,
    "zram_compress_some_per_compress_ms": ZRAM_COMPRESS_SOME_AXIS,
    "lmkd_min_adj": LMKD_MIN_ADJ_AXIS,
    "lmkd_kill_timeout_ms": LMKD_KILL_TIMEOUT_AXIS,
    "lmkd_kill_heaviest": LMKD_KILL_HEAVIEST_AXIS,
}

# 7.37：`MemcgGlobalCostBenefitReport.slice_grid()` 可用的 11 个行字段（顺序 = `_row_view(row).params` 键序；
# `group_compressibility` 不在 REPORT_FIELD_AXES 里：按 `compressibility_group` 拼 `group.<组名>.compressibility`）
REPORT_SLICE_FIELDS: Tuple[str, ...] = (
    "low_kb",
    "protect_low",
    "compress_ms_per_mb",
    "swap_cost_some_per_mb",
    "zram_compress_ms_per_mb",
    "zram_compress_incompressible_ms_per_mb",
    "zram_compress_some_per_compress_ms",
    "group_compressibility",
    "lmkd_min_adj",
    "lmkd_kill_timeout_ms",
    "lmkd_kill_heaviest",
)


@dataclass(frozen=True)
class MemcgGlobalCostBenefitRow:
    """`run_memcg_global_cost_benefit_scan` 网格里一个点的代价-收益展开。"""

    low_kb: int  # 被扫轴的整机 low 水位（全局回收目标）
    protect_low: bool  # 被扫轴的 memory.low 保护开关
    free_floor_kb: int  # 收益：全程宿主空闲最低点（越高越好，pareto / score 时须标 maximize）
    under_min_steps: int  # 体验：整机回收后仍低于 min 的步数（越小越好）
    under_min_peak_kb: int  # 体验：全程 under_min_kb 最大值（越小越好）
    protected_steps_total: int  # 保护收益：受保护组的「组·步」数（越大越好）
    reclaimed_file_kb: int  # 整机回收的文件页 kB
    swapped_kb: int  # 整机换出的原始匿名页 kB（同时是换出代价的来源）
    compress_ms: float  # 代价：整机换出的 zram 压缩 CPU 耗时（ms）
    swap_cost_some: float  # 代价：整机换出叠加到整机 some avg10 的增量合计（百分点）
    zram_peak_kb: int  # 代价：全机共享 zram 峰值占用
    donor_steps_total: int  # 代价：各组被整机回收动过的步数合计（Σ global_donor_steps.*）
    sys_psi_some_avg10: float  # 体验：整机 some avg10 末态
    sys_psi_full_avg10: float  # 体验：整机 full avg10 末态
    sys_psi_peak_some_avg10: float  # 体验：整机 some avg10 峰值
    sys_psi_peak_full_avg10: float  # 体验：整机 full avg10 峰值
    compress_ms_per_mb: float = 0.0  # 本点整机换出压缩耗时系数（未扫该轴时取 base link）
    swap_cost_some_per_mb: float = 0.0  # 本点整机换出 some 代价系数（未扫该轴时取 base link）
    zram_compress_ms: float = 0.0  # 代价：非线性 zram 压缩耗时 ms（7.26；未配置 link.zram_compress 时恒 0.0）
    zram_compress_cost_some: float = 0.0  # 代价：非线性压缩耗时叠加 some 的增量合计（7.26；同上恒 0.0）
    zram_compress_ms_per_mb: Optional[float] = None  # 轴快照（7.28）：可压缩页压缩耗时系数（未配 zram_compress → None）
    zram_compress_incompressible_ms_per_mb: Optional[float] = None  # 轴快照（7.28）：不可压缩页压缩耗时系数（同上）
    zram_compress_some_per_compress_ms: Optional[float] = None  # 轴快照（7.28）：压缩耗时 → some 反馈系数（同上）
    group_compressibility: Optional[float] = None  # 轴快照（7.28）：compressibility_group 的可压缩性（未指定组 → None）
    lmkd_kills: int = 0  # 代价（7.31）：整机 LMKD 兜底累计击杀成员数（未配 link.lmkd 时恒 0）
    lmkd_blocked_steps: int = 0  # 代价（7.31）：LMKD 兜底被冷却挡住或没候选的步数
    lmkd_blocked_kill_timeout: int = 0  # 代价（7.31）：被 kill_timeout_ms 冷却挡住的步数
    lmkd_blocked_no_victim: int = 0  # 代价（7.31）：没有 oom_score_adj >= min_adj 候选的步数
    lmkd_min_adj: Optional[int] = None  # 轴快照（7.31）：LMKD 击杀门槛 adj（未配 link.lmkd → None）
    lmkd_kill_timeout_ms: Optional[int] = None  # 轴快照（7.31）：LMKD 击杀冷却 ms（同上）
    lmkd_kill_heaviest: Optional[bool] = None  # 轴快照（7.31）：同 adj 是否先杀重进程（同上）
    # 7.32：LMKD 击杀明细（非标量，不进 `_row_summary` / pareto / score；取自同名 what-if 点）
    lmkd_killed_pids: Tuple[int, ...] = ()  # 明细（7.32）：按击杀顺序的 pid（未配 lmkd 或没杀 → ()）
    lmkd_blocked_reason_counts: Dict[str, int] = field(default_factory=dict)  # 明细（7.32）：阻断原因原字典（不补 0）
    lmkd_kill_records: Tuple[GlobalLinkKill, ...] = ()  # 明细（7.32）：GlobalLinkKill 记录（按步序 + 击杀序）

    @property
    def total_reclaimed_kb(self) -> int:
        """整机总共回收的内存 kB（文件页 + 换出原始匿名页）。"""
        return self.reclaimed_file_kb + self.swapped_kb


def _row_summary(row: MemcgGlobalCostBenefitRow) -> Dict[str, Any]:
    """把一行展开成 `指标名 → 数值`（供 `whatif_query.pareto / score` 读取）。"""
    return {
        "free_floor_kb": row.free_floor_kb,
        "under_min_steps": row.under_min_steps,
        "under_min_peak_kb": row.under_min_peak_kb,
        "protected_steps_total": row.protected_steps_total,
        "reclaimed_file_kb": row.reclaimed_file_kb,
        "swapped_kb": row.swapped_kb,
        "total_reclaimed_kb": row.total_reclaimed_kb,
        "compress_ms": row.compress_ms,
        "swap_cost_some": row.swap_cost_some,
        "zram_peak_kb": row.zram_peak_kb,
        "donor_steps_total": row.donor_steps_total,
        "sys_psi_some_avg10": row.sys_psi_some_avg10,
        "sys_psi_full_avg10": row.sys_psi_full_avg10,
        "sys_psi_peak_some_avg10": row.sys_psi_peak_some_avg10,
        "sys_psi_peak_full_avg10": row.sys_psi_peak_full_avg10,
        "zram_compress_ms": row.zram_compress_ms,
        "zram_compress_cost_some": row.zram_compress_cost_some,
        "lmkd_kills": row.lmkd_kills,
        "lmkd_blocked_steps": row.lmkd_blocked_steps,
        "lmkd_blocked_kill_timeout": row.lmkd_blocked_kill_timeout,
        "lmkd_blocked_no_victim": row.lmkd_blocked_no_victim,
    }


@dataclass(frozen=True)
class _RowView:
    """`whatif_query` 需要的点视图：`.params` + `.summary` + 原始 row。"""

    params: Dict[str, Any]
    summary: Dict[str, Any]
    row: MemcgGlobalCostBenefitRow


def _view_metric(view: _RowView, name: str) -> Any:
    if name in view.summary:
        return view.summary[name]
    raise ValueError(f"未知的 MemcgGlobalCostBenefitRow 指标 {name!r}")


def _row_view(row: MemcgGlobalCostBenefitRow) -> _RowView:
    params = {
        "low_kb": row.low_kb,
        "protect_low": row.protect_low,
        "compress_ms_per_mb": row.compress_ms_per_mb,
        "swap_cost_some_per_mb": row.swap_cost_some_per_mb,
        "zram_compress_ms_per_mb": row.zram_compress_ms_per_mb,
        "zram_compress_incompressible_ms_per_mb": row.zram_compress_incompressible_ms_per_mb,
        "zram_compress_some_per_compress_ms": row.zram_compress_some_per_compress_ms,
        "group_compressibility": row.group_compressibility,
        "lmkd_min_adj": row.lmkd_min_adj,
        "lmkd_kill_timeout_ms": row.lmkd_kill_timeout_ms,
        "lmkd_kill_heaviest": row.lmkd_kill_heaviest,
    }
    return _RowView(params=params, summary=_row_summary(row), row=row)


@dataclass(frozen=True)
class MemcgGlobalCostBenefitReport:
    """`run_memcg_global_cost_benefit_scan` 的返回值：扫描轴 + 行 + 底层 `MemcgGlobalWhatIfResult`。"""

    grid: MemcgGlobalWhatIfResult
    low_kb: Tuple[int, ...]
    protect_low: Tuple[bool, ...]
    rows: Tuple[MemcgGlobalCostBenefitRow, ...]
    compress_ms_per_mb: Tuple[float, ...] = ()
    swap_cost_some_per_mb: Tuple[float, ...] = ()
    zram_compress_ms_per_mb: Tuple[float, ...] = ()
    zram_compress_incompressible_ms_per_mb: Tuple[float, ...] = ()
    zram_compress_some_per_compress_ms: Tuple[float, ...] = ()
    compressibility_group: Optional[str] = None
    group_compressibility: Tuple[float, ...] = ()
    lmkd_min_adj: Tuple[int, ...] = ()
    lmkd_kill_timeout_ms: Tuple[int, ...] = ()
    lmkd_kill_heaviest: Tuple[bool, ...] = ()

    def __len__(self) -> int:
        return len(self.rows)

    @property
    def axis_names(self) -> Tuple[str, ...]:
        """本次扫描的规范轴名（与 `grid.axis_names` 一致）。"""
        return self.grid.axis_names

    def find(
        self,
        low_kb: int,
        protect_low: bool,
        *,
        compress_ms_per_mb: Optional[float] = None,
        swap_cost_some_per_mb: Optional[float] = None,
        zram_compress_ms_per_mb: Optional[float] = None,
        zram_compress_incompressible_ms_per_mb: Optional[float] = None,
        zram_compress_some_per_compress_ms: Optional[float] = None,
        group_compressibility: Optional[float] = None,
        lmkd_min_adj: Optional[int] = None,
        lmkd_kill_timeout_ms: Optional[int] = None,
        lmkd_kill_heaviest: Optional[bool] = None,
    ) -> MemcgGlobalCostBenefitRow:
        """按轴取值查唯一的行；未给的可选轴不参与匹配。

        - 给了不存在的取值 → `KeyError`；
        - 没给齐可选轴且匹配到多行 → `ValueError`（提示补全 `OPTIONAL_AXES` 里的其余轴）。
        """
        wanted: Dict[str, Any] = {"low_kb": low_kb, "protect_low": protect_low}
        if compress_ms_per_mb is not None:
            wanted["compress_ms_per_mb"] = compress_ms_per_mb
        if swap_cost_some_per_mb is not None:
            wanted["swap_cost_some_per_mb"] = swap_cost_some_per_mb
        if zram_compress_ms_per_mb is not None:
            wanted["zram_compress_ms_per_mb"] = zram_compress_ms_per_mb
        if zram_compress_incompressible_ms_per_mb is not None:
            wanted["zram_compress_incompressible_ms_per_mb"] = (
                zram_compress_incompressible_ms_per_mb
            )
        if zram_compress_some_per_compress_ms is not None:
            wanted["zram_compress_some_per_compress_ms"] = (
                zram_compress_some_per_compress_ms
            )
        if group_compressibility is not None:
            wanted["group_compressibility"] = group_compressibility
        if lmkd_min_adj is not None:
            wanted["lmkd_min_adj"] = lmkd_min_adj
        if lmkd_kill_timeout_ms is not None:
            wanted["lmkd_kill_timeout_ms"] = lmkd_kill_timeout_ms
        if lmkd_kill_heaviest is not None:
            wanted["lmkd_kill_heaviest"] = lmkd_kill_heaviest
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
        metrics: Any = PARETO_METRICS,
        *,
        maximize: Any = (),
    ) -> List[MemcgGlobalCostBenefitRow]:
        """多指标帕累托前沿（默认越小越好，`maximize` 里的指标越大越好），保持行顺序。

        直接委托 `whatif_query.pareto`：`a` 支配 `b` ⇔ 全部指标不差于 `b` 且至少一项严格更优，
        向量完全相同的行只留先出现的；`metrics` 为空 / `maximize` 越界 / 指标未知 → `ValueError`。

        7.66：`metrics` 每项与 `maximize` 每项还可为排序键表达式节点（十类，行字段名即指标名，如 `avg_by(轴, 指标)`、
        `指标 - avg_by(轴, 指标)`）：按 `(行, grid 点)` 对委托 `whatif_query.pareto`——指标名取行指标（旧路径），表达式节点经
        `sort_key_values` 在整个网格点上求逐点数值列（`axis_getter = point_axis(grid 点, 轴)`）；`maximize` 可直接传单个节点；
        返回前沿里的原 `row` 对象，保持行顺序。
        """
        views = [_row_view(row) for row in self.rows]
        pairs = list(zip(views, self.grid.points))
        front = pareto_query(
            pairs,
            metrics,
            maximize=maximize,
            metric_value=lambda pair, name: _view_metric(pair[0], name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return [view.row for view, _point in front]

    def score(
        self,
        weights: Mapping[Any, float],
        *,
        maximize: Any = (),
    ) -> List[Tuple[MemcgGlobalCostBenefitRow, float]]:
        """多指标 min–max 归一化加权评分（越小越好），返回 `[(row, score)]` 按分数升序稳定排序。

        直接委托 `whatif_query.score`：`score = round(Σ weight × norm, 6)`，`max == min` → `norm = 0.0`；
        `weights` 为空 / 非数值 / 为负、`maximize` 越界、指标未知 → `ValueError`。

        7.66：`weights` 的键与 `maximize` 每项还可为排序键表达式节点（如 `avg_by(轴, 指标)`；节点可哈希直接作键）：按
        `(行, grid 点)` 对委托 `whatif_query.score`——权重校验 / 归一化 / 打分按归一后的键进行（重复键报 `weights 含有重复指标 ...`），
        表达式节点经 `sort_key_values` 在整个网格点上求逐点数值列（`axis_getter = point_axis(grid 点, 轴)`）；返回 `[(row, score)]`。
        """
        views = [_row_view(row) for row in self.rows]
        pairs = list(zip(views, self.grid.points))
        ranked = score_query(
            pairs,
            weights,
            maximize=maximize,
            metric_value=lambda pair, name: _view_metric(pair[0], name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return [(view.row, value) for (view, _point), value in ranked]

    def detail_rows(self) -> List[Dict[str, Any]]:
        """按 `rows` 顺序把每行的轴快照与 LMKD 击杀明细展开成可 JSON 化的表格行（7.32，与 `pareto / score` 的标量指标互补）：

        `{**_row_view(row).params（low_kb / protect_low / 9 条可选轴快照，共 11 键）, "lmkd_kills", "lmkd_blocked_steps",
        "lmkd_killed_pids"（list 副本）, "lmkd_blocked_reason_counts"（dict 副本）, "lmkd_kill_records"
        （`kill_record_dict` 列表）}`；返回的都是副本，改返回值不影响 `rows` / `grid`。
        """
        out: List[Dict[str, Any]] = []
        for row in self.rows:
            detail: Dict[str, Any] = dict(_row_view(row).params)
            detail["lmkd_kills"] = row.lmkd_kills
            detail["lmkd_blocked_steps"] = row.lmkd_blocked_steps
            detail["lmkd_killed_pids"] = list(row.lmkd_killed_pids)
            detail["lmkd_blocked_reason_counts"] = dict(row.lmkd_blocked_reason_counts)
            detail["lmkd_kill_records"] = [
                kill_record_dict(kill) for kill in row.lmkd_kill_records
            ]
            out.append(detail)
        return out

    # ---------- 7.33：跨行（跨网格点）LMKD 击杀汇总视图 ----------
    def kills_by_pid(self) -> Dict[int, Dict[str, Any]]:
        """把全部行（= 全部网格点）的 LMKD 击杀记录按 pid 聚合（7.33，跨点汇总视图）。

        取自 `rows[*].lmkd_kill_records`（与 `grid.kills_by_pid()` 逐字段一致，行 ↔ 点 1:1）：
        返回 `pid → {pid, name, group, oom_score_adj, kills, freed_kb_total, ts_ms}`（键序 = `KILLS_BY_PID_KEYS`，
        pid 按首次被杀的先后）；没有任何击杀 → `{}`。实现见 `memcg_global_whatif.aggregate_kills_by_pid`。
        """
        return aggregate_kills_by_pid(row.lmkd_kill_records for row in self.rows)

    def kill_timeline(self) -> List[Dict[str, Any]]:
        """把全部行（= 全部网格点）的 LMKD 击杀记录按 `ts_ms` 汇成击杀时间轴（7.33，跨点汇总视图）。

        取自 `rows[*].lmkd_kill_records`（与 `grid.kill_timeline()` 逐字段一致）：返回按 `ts_ms` 升序的列表，
        每条 `{ts_ms, kills, freed_kb_total, pids, points}`（键序 = `KILL_TIMELINE_KEYS`）；没有任何击杀 → `[]`。
        实现见 `memcg_global_whatif.aggregate_kill_timeline`。
        """
        return aggregate_kill_timeline(row.lmkd_kill_records for row in self.rows)

    # ---------- 7.34：子网格过滤（按轴取值）与逐条击杀的按点归属 ----------
    def subset(
        self,
        *,
        low_kb: Optional[int] = None,
        protect_low: Optional[bool] = None,
        compress_ms_per_mb: Optional[float] = None,
        swap_cost_some_per_mb: Optional[float] = None,
        zram_compress_ms_per_mb: Optional[float] = None,
        zram_compress_incompressible_ms_per_mb: Optional[float] = None,
        zram_compress_some_per_compress_ms: Optional[float] = None,
        group_compressibility: Optional[float] = None,
        lmkd_min_adj: Optional[int] = None,
        lmkd_kill_timeout_ms: Optional[int] = None,
        lmkd_kill_heaviest: Optional[bool] = None,
    ) -> "MemcgGlobalCostBenefitReport":
        """按轴取值过滤出子报告（7.34，闭合 7.33 遗留「无按参数过滤子网格视图」）。

        - 关键字取 `None` = 不限制该轴（与 `find` 同语义）；给了非 `None` 值才参与过滤（`protect_low=False`、
          `lmkd_kill_heaviest=False`、`lmkd_kill_timeout_ms=0` 都算「给了」）；
        - 字段名经 `REPORT_FIELD_AXES` 映射成底层网格轴名（`group_compressibility` → `group.<compressibility_group>.compressibility`，
          要求本次扫描指定了 `compressibility_group`）→ 委托 `self.grid.subset(grid_criteria)`；
        - 返回**新的** `MemcgGlobalCostBenefitReport`：`rows` 只留匹配 `wanted` 字段的行（原行对象不可变，直接复用）、
          `grid` = 子网格、各轴元组属性收窄为子网格里实际出现过的取值（未扫的轴仍是原空元组）、
          `compressibility_group` 不变；原报告不被修改；
        - 报错都是 `ValueError`：没有任何轴条件（`subset 至少需要一个轴条件`）、没指定组却按 `group_compressibility`
          过滤（`group_compressibility 过滤需要本次扫描指定了 compressibility_group`）、过滤的轴本次没扫
          （`本次扫描没有扫轴 '...'（已扫轴: ...）`）、取值不在该轴取值序列里 / 过滤后没有任何行（委托 `grid.subset`，
          文案见 `memcg_global_whatif.select_subgrid`）。
        """
        wanted: Dict[str, Any] = {}
        for field_name, value in (
            ("low_kb", low_kb),
            ("protect_low", protect_low),
            ("compress_ms_per_mb", compress_ms_per_mb),
            ("swap_cost_some_per_mb", swap_cost_some_per_mb),
            ("zram_compress_ms_per_mb", zram_compress_ms_per_mb),
            ("zram_compress_incompressible_ms_per_mb", zram_compress_incompressible_ms_per_mb),
            ("zram_compress_some_per_compress_ms", zram_compress_some_per_compress_ms),
            ("group_compressibility", group_compressibility),
            ("lmkd_min_adj", lmkd_min_adj),
            ("lmkd_kill_timeout_ms", lmkd_kill_timeout_ms),
            ("lmkd_kill_heaviest", lmkd_kill_heaviest),
        ):
            if value is not None:
                wanted[field_name] = value
        if not wanted:
            raise ValueError("subset 至少需要一个轴条件")
        grid_criteria: Dict[str, Any] = {}
        for field_name, value in wanted.items():
            if field_name == "group_compressibility":
                if self.compressibility_group is None:
                    raise ValueError(
                        "group_compressibility 过滤需要本次扫描指定了 compressibility_group"
                    )
                axis = group_compressibility_axis(self.compressibility_group)
            else:
                axis = REPORT_FIELD_AXES[field_name]
            if axis not in self.grid.axis_names:
                raise ValueError(
                    f"本次扫描没有扫轴 {axis!r}（已扫轴: {', '.join(self.grid.axis_names)}）"
                )
            grid_criteria[axis] = value
        grid_sub = self.grid.subset(grid_criteria)
        rows_sub = tuple(
            row
            for row in self.rows
            if all(getattr(row, name) == value for name, value in wanted.items())
        )
        updates: Dict[str, Any] = {}
        for field_name, axis in REPORT_FIELD_AXES.items():
            if axis in grid_sub.axis_values:
                updates[field_name] = grid_sub.axis_values[axis]
        if self.compressibility_group is not None:
            group_axis = group_compressibility_axis(self.compressibility_group)
            if group_axis in grid_sub.axis_values:
                updates["group_compressibility"] = grid_sub.axis_values[group_axis]
        return replace(self, grid=grid_sub, rows=rows_sub, **updates)

    # ---------- 7.41：跨报告行的派生指标过滤（slice_grid 的指标侧补充） ----------
    def filter_grid(
        self,
        where: Any = None,
        *,
        criteria: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> "MemcgGlobalCostBenefitReport":
        """按行级派生指标（可叠加行字段切片条件）过滤出子报告（7.41；7.43 支持 all / any / not 布尔组合与嵌套，闭合 7.42 报告 §6 遗留 1）。

        - `where`：指标条件，写法同 `MemcgGlobalWhatIfResult.filter_grid`（`MetricWhere` / `MetricAll` /
          `MetricAny` / `MetricNot` / 三元组 / 映射 / 布尔映射 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` /
          序列，序列是隐式 AND；7.43 起可任意嵌套，入口经 `normalize_filter`，嵌套层数上限 `FILTER_MAX_DEPTH = 32`）；
          可用指标名 = `_row_summary` 的 21 个键（`free_floor_kb / under_min_steps /
          under_min_peak_kb / protected_steps_total / reclaimed_file_kb / swapped_kb / total_reclaimed_kb /
          compress_ms / swap_cost_some / zram_peak_kb / donor_steps_total / sys_psi_some_avg10 /
          sys_psi_full_avg10 / sys_psi_peak_some_avg10 / sys_psi_peak_full_avg10 / zram_compress_ms /
          zram_compress_cost_some / lmkd_kills / lmkd_blocked_steps / lmkd_blocked_kill_timeout /
          lmkd_blocked_no_victim`），未知指标报 `未知的 MemcgGlobalCostBenefitRow 指标 '...'`；注意
          `first_under_min_step` 不在行摘要里（用 `under_min_steps` 替代）；
        - `criteria`（行字段 → 切片条件）与关键字参数先走 `slice_grid()` 收窄子报告（写法同 `slice_grid`：标量
          等值 / 多取值 / `range` / `AxisWindow`，报错沿用 `slice_grid` 文案）；只给行条件不给 `where`（或 `where`
          为空序列）时等价于 `slice_grid()`（返回该新对象）；两者都没给报
          `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；
        - 返回**新的** `MemcgGlobalCostBenefitReport`：`rows` 保序复用满足条件的行对象、`grid` = 对应子网格
          （点与保留行 1:1 复用）、各轴元组属性按保留行收窄（未扫轴仍空元组）、`compressibility_group` 不变；
          原报告不被修改；
        - 过滤后没有任何行 → `ValueError`：`按指标条件 lmkd_kills >= 9 过滤后没有任何行（当前子报告共 3 行）`
          （布尔组合经 `describe_filter` 格式化）；
          条件格式 / 运算符 / `bool` / `None` / 不可比较类型报错见 `memcg_global_filter`。
        """
        if criteria is not None or kwargs:
            base = self.slice_grid(criteria, **kwargs)
        else:
            base = self
        expr = normalize_filter(where)
        if expr is None:
            if base is self:
                raise ValueError(
                    "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
                )
            return base
        kept_pairs = filter_by_metrics(
            list(zip(base.rows, base.grid.points)),
            expr,
            metric_getter=lambda pair, name: _view_metric(_row_view(pair[0]), name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        if not kept_pairs:
            raise ValueError(
                f"按指标条件 {describe_filter(expr)} 过滤后没有任何行（当前子报告共 {len(base.rows)} 行）"
            )
        kept_rows: List[MemcgGlobalCostBenefitRow] = [row for row, _p in kept_pairs]
        kept_points: List[MemcgGlobalWhatIfPoint] = [p for _r, p in kept_pairs]
        narrowed = narrow_axis_values(
            base.grid.axis_names, base.grid.axis_values, kept_points
        )
        grid_sub = replace(base.grid, axis_values=narrowed, points=tuple(kept_points))
        updates: Dict[str, Any] = {}
        for field_name, axis in REPORT_FIELD_AXES.items():
            if axis in grid_sub.axis_values:
                updates[field_name] = grid_sub.axis_values[axis]
        if self.compressibility_group is not None:
            group_axis = group_compressibility_axis(self.compressibility_group)
            if group_axis in grid_sub.axis_values:
                updates["group_compressibility"] = grid_sub.axis_values[group_axis]
        return replace(self, grid=grid_sub, rows=tuple(kept_rows), **updates)

    # ---------- 7.44：跨报告行按派生指标排序取前 N 名（filter_grid 的排序侧补充） ----------
    def top_grid(
        self, metric: Any, n: int, *, maximize: bool = False
    ) -> "MemcgGlobalCostBenefitReport":
        """按行级数值指标排序取前 N 名的子报告（7.44，闭合 7.43 报告 §6 遗留「`filter_grid` 无排序 Top-N」）。

        - `metric`：指标名 = `_row_summary` 的 21 个键（与 `pareto / score / filter_grid` 同一 `_view_metric` 口径：
          `free_floor_kb` / `under_min_steps` / `under_min_peak_kb` / `protected_steps_total` / `reclaimed_file_kb` /
          `swapped_kb` / `total_reclaimed_kb` / `compress_ms` / `swap_cost_some` / `zram_peak_kb` /
          `donor_steps_total` / `sys_psi_*` 四项 / `zram_compress_ms` / `zram_compress_cost_some` / `lmkd_kills` /
          `lmkd_blocked_steps` / `lmkd_blocked_kill_timeout` / `lmkd_blocked_no_victim`）；未知指标（含
          `first_under_min_step` 与明细字段）报 `未知的 MemcgGlobalCostBenefitRow 指标 '...'`；
        - `n`：取前几名，必须是 `>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于行数时
          返回全部行的全排序（不报错）；
        - `maximize`：默认 `False` 越小越好（与 `pareto / score` 同一默认方向），`True` 越大越好（如按
          `free_floor_kb` / `protected_steps_total` 取收益最大的前 N 行）；非 bool 报 `maximize 必须是 bool，得到 ...`；
        - 取值口径：某行为 `None` 报 `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与
          `whatif_query` 逐字一致）；`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`；
        - 稳定排序：取值并列时保持原报告顺序；返回**新的** `MemcgGlobalCostBenefitReport`：`rows` 按**排名顺序**
          （最优在前）复用原不可变行对象、`grid` = 子网格（`points` 与保留行 1:1 逐 id 复用、`axis_names` 保留、
          `axis_values` 收窄）、各轴元组属性（`REPORT_FIELD_AXES` + 带组名 `group_compressibility`）按保留行收窄
          （未扫轴仍空元组）、`compressibility_group` 不变；原报告不被修改；
        - 常与 `filter_grid` / `slice_grid` / `subset` 连用（先过滤再排序取头部）；子报告上 `find / pareto / score /
          detail_rows / 跨点视图 / blocked_reason_pivot / export_blocked_reason_pivot / subset / slice_grid /
          filter_grid / top_grid` 照常可用。实现委托 `whatif_query.top_points`（见 knowledge/04 4.29 节）。
        7.65：`metric` 还可传排序键表达式节点（`memcg_global_filter` 的十类节点：`MetricBinary` / `MetricCall` / `MetricNeg` 与七类聚合节点，
        可任意嵌套，如 `avg_by("link.lmkd.kill_timeout_ms", "lmkd_blocked_steps")`、`quantile_by("link.lmkd.kill_timeout_ms", "lmkd_blocked_steps", 90)`、
        `avg_by("link.lmkd.kill_timeout_ms", "lmkd_blocked_steps") - "lmkd_blocked_steps"`）；表达式键在**整份报告的候选点集**（全部 `(行, 点)` 对）上求值：
        行指标经 `_view_metric(_row_view(row), name)`、分组轴读 `point.params[轴名]`（`axis_getter=lambda pair, axis: point_axis(pair[1], axis)`）；
        折成指标名的节点与直接传指标名同序、折成常量的节点每行同值稳定保序；表达式键报错主语是归一后的指标名或表达式描述。
        """
        ranked = top_points(
            list(zip(self.rows, self.grid.points)),
            metric,
            n,
            maximize=maximize,
            metric_value=lambda pair, name: _view_metric(_row_view(pair[0]), name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        kept_rows = tuple(row for (row, _point), _value in ranked)
        kept_points = tuple(point for (_row, point), _value in ranked)
        narrowed = narrow_axis_values(
            self.grid.axis_names, self.grid.axis_values, kept_points
        )
        grid_sub = replace(self.grid, axis_values=narrowed, points=kept_points)
        updates: Dict[str, Any] = {}
        for field_name, axis in REPORT_FIELD_AXES.items():
            if axis in grid_sub.axis_values:
                updates[field_name] = grid_sub.axis_values[axis]
        if self.compressibility_group is not None:
            group_axis = group_compressibility_axis(self.compressibility_group)
            if group_axis in grid_sub.axis_values:
                updates["group_compressibility"] = grid_sub.axis_values[group_axis]
        return replace(self, grid=grid_sub, rows=kept_rows, **updates)

    # ---------- 7.46：多指标字典序 Top-N 与按轴分组每组 Top-N（top_grid 的排序侧增强） ----------
    def top_grid_multi(
        self, metrics: Any, n: int, *, maximize: Any = ()
    ) -> "MemcgGlobalCostBenefitReport":
        """按多个行级数值指标做字典序排序取前 N 名的子报告（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 单指标无多指标字典序」）。

        - `metrics`：非空指标名序列（字典序：先比第 1 个，相等再比下一个），每个名字口径同 `top_grid`（`_view_metric(
          _row_view(row), name)`：`_row_summary` 的 21 键如 `free_floor_kb` / `under_min_steps` / `compress_ms` /
          `swapped_kb` / `lmkd_kills` / `lmkd_blocked_steps` / `zram_compress_ms`；未知指标（含 `first_under_min_step` 与
          明细字段）报 `未知的 MemcgGlobalCostBenefitRow 指标 '...'`）；传单个字符串报 `metrics 必须是指标名序列（如
          [...]），不能只传一个字符串 '...'`；空序列报 `metrics 不能为空`；某项不是非空字符串报
          `metrics 里的每个指标名必须是非空字符串，得到 ...`；重复指标报 `metrics 不能有重复指标 '...'`；
        - `maximize`：指标名序列或单个指标名（默认 `()` = 全部越小越好；与 `pareto` / `score` 同一约定），列在其中的
          指标越大越好；非序列 / 含 bool 等报 `maximize 必须是指标名序列或单个指标名，得到 ...`，某项不是非空字符串
          报 `maximize 里的每个指标名必须是非空字符串，得到 ...`，含不在 `metrics` 里的指标报
          `maximize 含有不在 metrics 中的指标: '...'`；
        - `n`：`>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于行数时返回全部行的全排序；
        - 校验顺序：`metrics` → `maximize` → `n` → 无行 `points 不能为空` → 逐个指标取值校验；并列稳定：整个指标向量
          完全并列时保持原报告顺序；单指标、`maximize=()` 时与 `top_grid(metric, n, maximize=False)` 同序；
        - 返回**新的** `MemcgGlobalCostBenefitReport`：`rows` 与 `grid.points` 按**排名顺序** 1:1 逐 id 复用、
          `grid.axis_values` 与 `REPORT_FIELD_AXES` 轴元组属性及带组名 `group_compressibility`（`compressibility_group`
          非 None 时）按保留行收窄、`compressibility_group` 等其余属性不变；原报告不被修改。实现委托
          `whatif_query.top_points_multi`（见 knowledge/04 4.31 节）。
        7.65：`metrics` 每项还可为排序键表达式节点（与 `top_grid` 同一节点口径，整列在整份报告的 `(行, 点)` 上求值、分组轴读点参数），
        `maximize` 每项同理且可直接传单个节点（如 `maximize=[avg_by("link.lmkd.kill_timeout_ms", "lmkd_blocked_steps")]`）；节点先归一，
        折成指标名 / 常量的节点与同值字符串 / 常量同口径去重（`[lmkd_blocked_steps + 0, "lmkd_blocked_steps"]` 报重复）。
        """
        ranked = top_points_multi(
            list(zip(self.rows, self.grid.points)),
            metrics,
            n,
            maximize=maximize,
            metric_value=lambda pair, name: _view_metric(_row_view(pair[0]), name),
            axis_getter=lambda pair, axis: point_axis(pair[1], axis),
        )
        return self._subreport([(row, point) for (row, point), _values in ranked])

    def top_grid_by(
        self, group_by: Sequence[str], metric: Any, n: int, *, maximize: bool = False
    ) -> "MemcgGlobalCostBenefitReport":
        """按网格轴分组、每组内按单个行级指标取前 N 名的子报告（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 无分组 Top-N」）。

        - `group_by`：非空轴名序列（可一个轴如 `["link.lmkd.min_adj"]`，或多个轴；轴写法同 `parse_global_axis`，经
          `canonical_global_axis_name` 归一）；规则同 `pivot_n`：传单个字符串 / bytes / 映射 / 非可迭代报
          `group_by 必须是轴名序列（如 [...]），不能只传一个字符串 '...'` / `group_by 必须是轴名序列，得到 ...`，空序列
          `group_by 不能为空`，每个轴名必须是非空字符串（否则 `group_by 里的每个轴名必须是非空字符串，得到 ...`），未知轴
          `未知轴 '...'（本网格的轴: ...）` / `无法识别的轴名 ...`，归一后重复 `group_by 需要 N 个不同的轴（'...' 重复）`；
        - `metric` / `maximize` / `n` 口径同 `top_grid`（单指标、默认越小越好、`maximize` 必须是 bool、`n >= 1` 的 int）；
          校验顺序：`metric` → `maximize` → `n` → `group_by` → `points` 不能为空；
        - 分组与顺序：分组键 = 行所在网格点在 `group_by` 各轴上的取值元组；各组按 `group_by` 轴顺序对 `axis_values` 做
          笛卡尔展开（第 1 个轴最外层）依次输出、没有点的组跳过；组内按 `_view_metric(_row_view(row), metric)` 稳定排序
          取前 `min(n, 组内行数)` 名；
        - 返回**新的** `MemcgGlobalCostBenefitReport`：`rows` 与 `grid.points` 按上述顺序 1:1 逐 id 复用、`grid.axis_values`
          与 `REPORT_FIELD_AXES` 轴元组属性及带组名 `group_compressibility` 按保留行收窄、其余属性不变；原报告不被修改。
          实现委托 `whatif_query.top_points_by_group`（见 knowledge/04 4.31 节）。
        7.65：`metric` 还可传排序键表达式节点；表达式里的聚合 / 分组 / 嵌套聚合在**每个组自己的行集**上求值（候选点集 = 该组内的
        `(行, 点)` 对，组内只有 1 行时分组聚合即该行自身取值），不是整份报告口径。
        """
        row_by_point_id = {
            id(point): row for row, point in zip(self.rows, self.grid.points)
        }
        ranked = top_points_by_group(
            self.grid.points,
            metric,
            n,
            group_by,
            axis_names=self.grid.axis_names,
            axis_values=self.grid.axis_values,
            canonicalize=canonical_global_axis_name,
            maximize=maximize,
            metric_value=lambda point, name: _view_metric(
                _row_view(row_by_point_id[id(point)]), name
            ),
        )
        return self._subreport(
            [(row_by_point_id[id(point)], point) for point, _value in ranked]
        )

    def _subreport(
        self,
        kept_pairs: Sequence[Tuple[MemcgGlobalCostBenefitRow, MemcgGlobalWhatIfPoint]],
    ) -> "MemcgGlobalCostBenefitReport":
        """把按序复用的 `(row, point)` 列表收成新的子报告（7.46：`top_grid_multi` / `top_grid_by` 共用）。"""
        kept_rows = tuple(row for row, _point in kept_pairs)
        kept_points = tuple(point for _row, point in kept_pairs)
        narrowed = narrow_axis_values(
            self.grid.axis_names, self.grid.axis_values, kept_points
        )
        grid_sub = replace(self.grid, axis_values=narrowed, points=kept_points)
        updates: Dict[str, Any] = {}
        for field_name, axis in REPORT_FIELD_AXES.items():
            if axis in grid_sub.axis_values:
                updates[field_name] = grid_sub.axis_values[axis]
        if self.compressibility_group is not None:
            group_axis = group_compressibility_axis(self.compressibility_group)
            if group_axis in grid_sub.axis_values:
                updates["group_compressibility"] = grid_sub.axis_values[group_axis]
        return replace(self, grid=grid_sub, rows=kept_rows, **updates)


    def kill_attribution(self) -> List[Dict[str, Any]]:
        """逐条 LMKD 击杀的按点归属明细（7.34，跨点视图补上「哪个点杀的」）。

        按 `rows` 顺序 + 行内击杀顺序，每行 `{**_row_view(row).params, **kill_record_dict(kill)}`（键序 = 11 个
        行参数快照 → `KILL_RECORD_KEYS`：`ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`）；
        没有任何击杀 → `[]`。每次调用都新建字典与列表，改返回值不影响 `rows` / `grid`。
        """
        out: List[Dict[str, Any]] = []
        for row in self.rows:
            params = _row_view(row).params
            for kill in row.lmkd_kill_records:
                detail: Dict[str, Any] = dict(params)
                detail.update(kill_record_dict(kill))
                out.append(detail)
        return out

    # ---------- 7.35：跨行（跨网格点）LMKD 阻断原因分布视图 ----------
    def blocked_reasons(self) -> Dict[str, Dict[str, Any]]:
        """把全部行（= 全部网格点）的 LMKD 阻断原因计数按原因聚合（7.35，跨点汇总视图）。

        取自 `rows[*].lmkd_blocked_reason_counts`（与 `grid.blocked_reasons()` 逐字段一致，行 ↔ 点 1:1）：
        返回 `原因 → {reason, steps, points, max_per_point, share}`（键序 = `BLOCKED_BY_REASON_KEYS`，原因按首次
        出现的先后插入；`share` = 该原因占全部阻断次数的比例，round 6 位）；没有任何阻断 → `{}`。
        实现见 `memcg_global_whatif.aggregate_blocked_reasons`。
        """
        return aggregate_blocked_reasons(
            row.lmkd_blocked_reason_counts for row in self.rows
        )

    def blocked_reason_attribution(self) -> List[Dict[str, Any]]:
        """逐条（行 × 原因）的阻断归属明细（7.35，跨点视图补上「这个原因是在哪行参数上被挡的」）。

        按 `rows` 顺序 + 行内 `lmkd_blocked_reason_counts` 迭代顺序，每行 `{**_row_view(row).params, "reason",
        "blocked_steps"}`（键序 = 11 个行参数快照 → `BLOCKED_REASON_ROW_KEYS`），只出次数 > 0 的原因；没有任何
        阻断 → `[]`。每次调用都新建字典与列表；与 `grid.blocked_reason_attribution()` 的 2 个归属键逐行一致。
        """
        out: List[Dict[str, Any]] = []
        for row in self.rows:
            params = _row_view(row).params
            for reason, count in row.lmkd_blocked_reason_counts.items():
                if count <= 0:
                    continue
                detail: Dict[str, Any] = dict(params)
                detail["reason"] = reason
                detail["blocked_steps"] = count
                out.append(detail)
        return out

    # ---------- 7.36：跨点视图的 JSON / CSV 导出 ----------
    def export(self, kind: str, *, fmt: str = "json", indent: Optional[int] = 2) -> str:
        """把指定跨点视图导出为 JSON / CSV 文本（7.36，闭合 7.35 报告遗留「跨点视图无 JSON / CSV 导出」）。

        `kind` ∈ `VIEW_KINDS`（`kills_by_pid / kill_timeline / kill_attribution / blocked_reasons /
        blocked_reason_attribution`，即同名视图方法，取 `rows` 口径 = 行 ↔ 点 1:1）；`fmt` ∈ `{"json", "csv"}`；
        JSON 默认 `indent=2`（`None` → 单行紧凑），CSV 忽略 `indent`。返回文本末尾带一个换行符、
        `ensure_ascii=False`；只读（不改行 / 报告对象，没有击杀或阻断时导出 `"[]\\n"` 或只有表头）。
        实现委托模块级 `export_result_view`（见 `memcg_global_export.py` 与 knowledge/04 4.21）。
        """
        return export_result_view(self, kind, fmt=fmt, indent=indent)

    # ---------- 7.37：跨点网格的区间 / 多取值切片（subset 的推广） ----------
    def slice_grid(
        self,
        criteria: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> "MemcgGlobalCostBenefitReport":
        """按「行字段 → 切片条件」切出子报告（7.37，闭合 7.36 遗留「subset 只支持等值切片」）。

        - `criteria`（`行字段 → 条件` 映射）与关键字参数都可用（如 `slice_grid(lmkd_kill_timeout_ms=[0, 2000])`）；
        - 行字段 ∈ `REPORT_SLICE_FIELDS` 11 个（`low_kb / protect_low / compress_ms_per_mb / swap_cost_some_per_mb /
          zram_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms /
          group_compressibility / lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest`），经 `REPORT_FIELD_AXES`
          （`group_compressibility` 另按 `compressibility_group` 拼 `group.<组名>.compressibility`）映射成底层网格轴名；
        - 条件写法同 `MemcgGlobalWhatIfResult.slice_grid`：标量等值、多取值 `list / tuple / set / frozenset`、`range`、
          `AxisWindow`（`memcg_global_slice.AxisWindow`，区间只匹配非 bool 数值）；多字段之间 AND；
        - 返回**新的** `MemcgGlobalCostBenefitReport`：`rows` 用 `spec_matches` 只留满足条件的行（复用原行对象）、
          `grid` = 子网格、各轴元组属性收窄为子网格里实际出现过的取值（未扫轴仍是空元组）、`compressibility_group`
          不变；原报告不被修改；子报告上 `find / pareto / score / detail_rows / 跨点视图 / export / subset / slice_grid`
          照常可用；
        - 报错都是 `ValueError`：没有任何条件（`slice_grid 至少需要一个轴条件`）、条件不是映射（`切片条件必须是
          行字段 → 取值 映射`）、未知行字段（`未知的行字段 ...（可用: ...）`）、`group_compressibility` 切片但没指定
          `compressibility_group`（`group_compressibility 切片需要本次扫描指定了 compressibility_group`）、切片轴本次没扫
          （`本次扫描没有扫轴 '...'（已扫轴: ...）`），其余（取值越界 / 空集合 / range·区间无匹配 / 过滤后为空）委托
          `grid.slice_grid`（文案见 `memcg_global_slice` 与 knowledge/04 4.22）。
        """
        wanted: Dict[str, Any] = {}
        if criteria is not None:
            if not isinstance(criteria, Mapping):
                raise ValueError("切片条件必须是 行字段 → 取值 映射")
            wanted.update(criteria)
        wanted.update(kwargs)
        if not wanted:
            raise ValueError("slice_grid 至少需要一个轴条件")
        grid_criteria: Dict[str, Any] = {}
        for field_name, spec in wanted.items():
            if field_name == "group_compressibility":
                if self.compressibility_group is None:
                    raise ValueError(
                        "group_compressibility 切片需要本次扫描指定了 compressibility_group"
                    )
                axis = group_compressibility_axis(self.compressibility_group)
            elif field_name in REPORT_FIELD_AXES:
                axis = REPORT_FIELD_AXES[field_name]
            else:
                raise ValueError(
                    f"未知的行字段 {field_name!r}（可用: {', '.join(REPORT_SLICE_FIELDS)}）"
                )
            if axis not in self.grid.axis_names:
                raise ValueError(
                    f"本次扫描没有扫轴 {axis!r}（已扫轴: {', '.join(self.grid.axis_names)}）"
                )
            grid_criteria[axis] = spec
        grid_sub = self.grid.slice_grid(grid_criteria)
        rows_sub = tuple(
            row
            for row in self.rows
            if all(
                spec_matches(spec, _row_view(row).params.get(name))
                for name, spec in wanted.items()
            )
        )
        updates: Dict[str, Any] = {}
        for field_name, axis in REPORT_FIELD_AXES.items():
            if axis in grid_sub.axis_values:
                updates[field_name] = grid_sub.axis_values[axis]
        if self.compressibility_group is not None:
            group_axis = group_compressibility_axis(self.compressibility_group)
            if group_axis in grid_sub.axis_values:
                updates["group_compressibility"] = grid_sub.axis_values[group_axis]
        return replace(self, grid=grid_sub, rows=rows_sub, **updates)

    # ---------- 7.38：阻断原因 × 参数轴透视（7.40 加 metric 多口径） ----------
    def blocked_reason_pivot(
        self, axes: Sequence[str], *, metric: str = "steps"
    ) -> Dict[str, Dict[Tuple[Any, ...], Union[int, float]]]:
        """把阻断原因计数按参数轴取值做成透视表（7.38，闭合 7.37 报告遗留「阻断原因按参数列透视表未做」；
        7.40 加 `metric` 口径：`steps` 阻断次数 / `points` 被挡点数 / `share` 列内占比）。

        委托 `self.grid.blocked_reason_pivot(axes, metric=metric)`（`grid` 与 `rows` 1:1；子报告
        `subset() / slice_grid()` 的 `grid` 已是子网格）：`axes` 是非空轴名序列，用 `report.axis_names` 的规范网格轴名
        （如 `["link.lmkd.kill_timeout_ms"]` 或 `["link.low_kb", "link.lmkd.kill_timeout_ms"]`）；`metric` ∈
        `PIVOT_METRICS = ("steps", "points", "share")`（默认 `"steps"`；先校验口径再校验 `axes`，未知口径报
        `未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）`）；返回 `原因 → {轴取值元组 → 单元格}`（原因按首次
        出现先后、列按 `axes` 顺序做笛卡尔展开且每个原因对每列补 0、空阻断 `{}`；`steps` = 该列该原因次数合计 int、
        `points` = 该列出现过该原因的点数 int、`share` = 该原因在该列全部原因阻断次数里的占比 float round 6，列合计 0
        恒 0.0）；与 `report.blocked_reasons()` 对账：`steps` 口径每原因各列之和 == 该原因的 `steps`、`points` 口径
        各列之和 == 该原因的 `points`。报错文案同 `MemcgGlobalWhatIfResult.blocked_reason_pivot`（见
        `memcg_global_reason_pivot.py` 与 knowledge/04 4.23 / 4.25）。只读，每次调用都新建嵌套字典。
        """
        return self.grid.blocked_reason_pivot(axes, metric=metric)

    # ---------- 7.39：阻断原因透视表的 JSON / CSV 导出（7.40 透传 metric 口径） ----------
    def export_blocked_reason_pivot(
        self,
        axes: Sequence[str],
        *,
        metric: str = "steps",
        fmt: str = "json",
        indent: Optional[int] = 2,
    ) -> str:
        """把阻断原因透视表 `blocked_reason_pivot(axes, metric=metric)` 导出为 JSON / CSV 文本（7.39，闭合 7.38
        报告遗留「导出层只覆盖 5 张跨点视图，不含 7.38 新增的透视」；7.40 透传 `metric` 口径）。

        委托 `self.grid.export_blocked_reason_pivot(axes, metric=metric, fmt=fmt, indent=indent)`（`grid` 与 `rows`
        1:1，子报告 `subset() / slice_grid()` 的 `grid` 已是子网格）：`axes` 是非空轴名序列，用 `report.axis_names` 的
        规范网格轴名；`metric` ∈ `PIVOT_METRICS`（默认 `"steps"`；`"share"` 的 `count` 列是占比 float，导出层走
        `allow_float=True` 放行）；透视表按「原因序 × 列序」摊平成记录 `{"reason": 原因, <轴名>: 取值, ..., "count": 计数}`：
        `fmt="json"` → 记录数组文本（`ensure_ascii=False`、末尾 `\n`、空透视表 `"[]\n"`、`indent` 默认 2）；`fmt="csv"` →
        表头 `reason,<轴 1>,...,<轴 n>,count` + 每条记录一行（`\n` 换行、最少引号、`None → ""`、`bool → true|false`、
        tuple·list → `|` 连接，空透视表只剩表头）。只读、不写文件；`steps` 口径每原因各列合计 ==
        `report.blocked_reasons()[原因]["steps"]`、`points` 口径 == `points`；`axes` / `metric` 报错同
        `blocked_reason_pivot`，`fmt` / `indent` 报错同 `export`。口径与报错见 `memcg_global_export.py` 与
        knowledge/04 4.24 / 4.25。
        """
        return self.grid.export_blocked_reason_pivot(
            axes, metric=metric, fmt=fmt, indent=indent
        )


def _row_from_point(
    point: MemcgGlobalWhatIfPoint,
    base_link: GlobalLinkConfig,
    *,
    compressibility_group: Optional[str] = None,
    base_group_compressibility: Optional[float] = None,
) -> MemcgGlobalCostBenefitRow:
    """把一个网格点展开成 `MemcgGlobalCostBenefitRow`（未扫的可选轴取 `base_link` / 基准组的值）。"""
    params = point.params
    summary = point.summary
    zc = base_link.zram_compress
    lmkd = base_link.lmkd
    return MemcgGlobalCostBenefitRow(
        low_kb=params[LOW_KB_AXIS],
        protect_low=params[PROTECT_LOW_AXIS],
        free_floor_kb=summary["free_floor_kb"],
        under_min_steps=summary["under_min_steps"],
        under_min_peak_kb=summary["under_min_peak_kb"],
        protected_steps_total=summary["protected_steps_total"],
        reclaimed_file_kb=summary["global_reclaimed_file_kb"],
        swapped_kb=summary["global_swapped_kb"],
        compress_ms=summary["global_compress_ms"],
        swap_cost_some=summary["global_swap_cost_some"],
        zram_peak_kb=summary["zram_peak_kb"],
        donor_steps_total=summary["global_donor_steps_total"],
        sys_psi_some_avg10=summary["sys_psi_some_avg10"],
        sys_psi_full_avg10=summary["sys_psi_full_avg10"],
        sys_psi_peak_some_avg10=summary["sys_psi_peak_some_avg10"],
        sys_psi_peak_full_avg10=summary["sys_psi_peak_full_avg10"],
        compress_ms_per_mb=params.get(
            COMPRESS_MS_AXIS, base_link.compress_ms_per_mb
        ),
        swap_cost_some_per_mb=params.get(
            SWAP_COST_SOME_AXIS, base_link.swap_cost_some_per_mb
        ),
        zram_compress_ms=summary["global_zram_compress_ms"],
        zram_compress_cost_some=summary["global_zram_compress_cost_some"],
        zram_compress_ms_per_mb=params.get(
            ZRAM_COMPRESS_MS_AXIS,
            zc.compress_ms_per_mb if zc is not None else None,
        ),
        zram_compress_incompressible_ms_per_mb=params.get(
            ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS,
            zc.incompressible_ms_per_mb if zc is not None else None,
        ),
        zram_compress_some_per_compress_ms=params.get(
            ZRAM_COMPRESS_SOME_AXIS,
            zc.some_per_compress_ms if zc is not None else None,
        ),
        group_compressibility=(
            None
            if compressibility_group is None
            else params.get(
                group_compressibility_axis(compressibility_group),
                base_group_compressibility,
            )
        ),
        lmkd_kills=summary["lmkd_kills"],
        lmkd_blocked_steps=summary["lmkd_blocked_steps"],
        lmkd_blocked_kill_timeout=summary["lmkd_blocked_reason_counts.kill_timeout"],
        lmkd_blocked_no_victim=summary["lmkd_blocked_reason_counts.no_victim"],
        lmkd_min_adj=params.get(
            LMKD_MIN_ADJ_AXIS, lmkd.min_adj if lmkd is not None else None
        ),
        lmkd_kill_timeout_ms=params.get(
            LMKD_KILL_TIMEOUT_AXIS, lmkd.kill_timeout_ms if lmkd is not None else None
        ),
        lmkd_kill_heaviest=params.get(
            LMKD_KILL_HEAVIEST_AXIS, lmkd.kill_heaviest if lmkd is not None else None
        ),
        lmkd_killed_pids=point.lmkd_killed_pids,
        lmkd_blocked_reason_counts=dict(point.lmkd_blocked_reason_counts),
        lmkd_kill_records=point.lmkd_kill_records,
    )


def run_memcg_global_cost_benefit_scan(
    base_groups: Sequence[MemcgGroupConfig],
    members_factory: Callable[[], Iterable[MemcgMember]],
    steps: Iterable[Tuple[int, Sequence[MemcgCharge]]],
    *,
    low_kb: Sequence[int] = DEFAULT_LOW_KB,
    protect_low: Sequence[bool] = DEFAULT_PROTECT_LOW,
    compress_ms_per_mb: Optional[Sequence[float]] = None,
    swap_cost_some_per_mb: Optional[Sequence[float]] = None,
    zram_compress_ms_per_mb: Optional[Sequence[float]] = None,
    zram_compress_incompressible_ms_per_mb: Optional[Sequence[float]] = None,
    zram_compress_some_per_compress_ms: Optional[Sequence[float]] = None,
    compressibility_group: Optional[str] = None,
    group_compressibility: Optional[Sequence[float]] = None,
    lmkd_min_adj: Optional[Sequence[int]] = None,
    lmkd_kill_timeout_ms: Optional[Sequence[int]] = None,
    lmkd_kill_heaviest: Optional[Sequence[bool]] = None,
    config: Optional[MemcgConfig] = None,
    link: Optional[GlobalLinkConfig] = None,
    free_kb: int = 0,
    max_points: int = DEFAULT_MAX_POINTS,
) -> MemcgGlobalCostBenefitReport:
    """扫 `link.low_kb × link.protect_low`（可选追加整机换出代价轴 / 非线性 zram 轴），展开成代价-收益账本。

    - `low_kb` / `protect_low`：两个必扫轴的取值序列（默认 `(400, 500, 600)` / `(True, False)`），
      空序列 → `ValueError("<名> 不能为空")`；
    - `compress_ms_per_mb` / `swap_cost_some_per_mb`：可选整机换出代价轴（`None` = 不扫，所有行取 `link` 的基准值；
      空序列 → `ValueError("<名> 不能为空")`）；
    - 7.28 的 4 条非线性轴（`None` = 不扫，空序列 → `<名> 不能为空`）：
      `zram_compress_ms_per_mb` → `link.zram_compress.compress_ms_per_mb`、
      `zram_compress_incompressible_ms_per_mb` → `link.zram_compress.incompressible_ms_per_mb`、
      `zram_compress_some_per_compress_ms` → `link.zram_compress.some_per_compress_ms`（三条都要求基准
      `link.zram_compress` 非 None，否则网格首个点报 `参数组合 {...} 非法: link.zram_compress.* 轴需要 base link
      已配置 zram_compress（ZramCompressConfig）`）；`group_compressibility` → `group.<compressibility_group>.compressibility`
      （`group_compressibility` 给了但 `compressibility_group` 为 None → `group_compressibility 轴需要同时指定
      compressibility_group`；`compressibility_group` 给了但 `group_compressibility` 为 None → `compressibility_group
      需要同时提供 group_compressibility`；组名不在 `base_groups` → `未知的组: '<名>'（可用的组: …）`）；
    - 7.31 的 3 条 LMKD 兜底轴（`None` = 不扫，空序列 → `<名> 不能为空`）：`lmkd_min_adj` → `link.lmkd.min_adj`、
      `lmkd_kill_timeout_ms` → `link.lmkd.kill_timeout_ms`、`lmkd_kill_heaviest` → `link.lmkd.kill_heaviest`
      （三条都要求基准 `link.lmkd` 非 None，否则网格首个点报 `参数组合 {...} 非法: link.lmkd.* 轴需要 base link
      已配置 lmkd（LinkLmkdConfig）`；非法取值被 `validate_link_lmkd_config` 拦截：`min_adj 必须在 [0, 1000]
      之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`）；
    - 轴顺序固定：`low_kb → protect_low → [compress_ms_per_mb] → [swap_cost_some_per_mb] →
      [link.zram_compress.compress_ms_per_mb] → [link.zram_compress.incompressible_ms_per_mb] →
      [link.zram_compress.some_per_compress_ms] → [group.<组>.compressibility] → [link.lmkd.min_adj] →
      [link.lmkd.kill_timeout_ms] → [link.lmkd.kill_heaviest]`；其余校验（非法组合
      `参数组合 {...} 非法: ...`（如 `low_kb < min_kb`、系数为负、`protect_low=1`、非法 `order` / `compressibility`）、
      超 `max_points`）由 `run_memcg_global_grid` 给出；
    - `config` / `link` / `free_kb` / `max_points`：透传 `run_memcg_global_grid`（`link=None` → 默认
      `GlobalLinkConfig()`：min 0 / low 0 / 系数 0.0）；
    - 底层回放仍是 `run_memcg_global_grid`（每点新建成员账本、回放同一 `steps`），结果放在 `report.grid`；
      7.32 起每行还带同名点级 LMKD 击杀明细 `lmkd_killed_pids / lmkd_blocked_reason_counts / lmkd_kill_records`
      （未配 `link.lmkd` 或没杀没被挡时 `()` / `{}` / `()`），可用 `report.detail_rows()` 一次展开成明细表行。
    """
    lows = tuple(low_kb)
    if not lows:
        raise ValueError("low_kb 不能为空")
    protects = tuple(protect_low)
    if not protects:
        raise ValueError("protect_low 不能为空")
    cost_values: Optional[Tuple[float, ...]] = None
    if compress_ms_per_mb is not None:
        cost_values = tuple(compress_ms_per_mb)
        if not cost_values:
            raise ValueError("compress_ms_per_mb 不能为空")
    some_values: Optional[Tuple[float, ...]] = None
    if swap_cost_some_per_mb is not None:
        some_values = tuple(swap_cost_some_per_mb)
        if not some_values:
            raise ValueError("swap_cost_some_per_mb 不能为空")

    zc_ms_values: Optional[Tuple[float, ...]] = None
    if zram_compress_ms_per_mb is not None:
        zc_ms_values = tuple(zram_compress_ms_per_mb)
        if not zc_ms_values:
            raise ValueError("zram_compress_ms_per_mb 不能为空")
    zc_incomp_values: Optional[Tuple[float, ...]] = None
    if zram_compress_incompressible_ms_per_mb is not None:
        zc_incomp_values = tuple(zram_compress_incompressible_ms_per_mb)
        if not zc_incomp_values:
            raise ValueError("zram_compress_incompressible_ms_per_mb 不能为空")
    zc_some_values: Optional[Tuple[float, ...]] = None
    if zram_compress_some_per_compress_ms is not None:
        zc_some_values = tuple(zram_compress_some_per_compress_ms)
        if not zc_some_values:
            raise ValueError("zram_compress_some_per_compress_ms 不能为空")

    comp_values: Optional[Tuple[float, ...]] = None
    if group_compressibility is not None:
        comp_values = tuple(group_compressibility)
        if not comp_values:
            raise ValueError("group_compressibility 不能为空")
        if compressibility_group is None:
            raise ValueError("group_compressibility 轴需要同时指定 compressibility_group")
    elif compressibility_group is not None:
        raise ValueError("compressibility_group 需要同时提供 group_compressibility")

    # 7.31：3 条 LMKD 兜底轴（None = 不扫；空序列报 `<名> 不能为空`；基准 link.lmkd=None 的守卫由网格首个点给出）
    lmkd_adj_values: Optional[Tuple[int, ...]] = None
    if lmkd_min_adj is not None:
        lmkd_adj_values = tuple(lmkd_min_adj)
        if not lmkd_adj_values:
            raise ValueError("lmkd_min_adj 不能为空")
    lmkd_timeout_values: Optional[Tuple[int, ...]] = None
    if lmkd_kill_timeout_ms is not None:
        lmkd_timeout_values = tuple(lmkd_kill_timeout_ms)
        if not lmkd_timeout_values:
            raise ValueError("lmkd_kill_timeout_ms 不能为空")
    lmkd_heaviest_values: Optional[Tuple[bool, ...]] = None
    if lmkd_kill_heaviest is not None:
        lmkd_heaviest_values = tuple(lmkd_kill_heaviest)
        if not lmkd_heaviest_values:
            raise ValueError("lmkd_kill_heaviest 不能为空")

    base_names = [g.name for g in base_groups]
    base_group_c: Optional[float] = None
    if compressibility_group is not None:
        if compressibility_group not in base_names:
            raise ValueError(
                f"未知的组: {compressibility_group!r}（可用的组: {', '.join(base_names)}）"
            )
        base_group_c = next(
            g.compressibility for g in base_groups if g.name == compressibility_group
        )

    axes: Dict[str, Sequence[Any]] = {
        LOW_KB_AXIS: lows,
        PROTECT_LOW_AXIS: protects,
    }
    if cost_values is not None:
        axes[COMPRESS_MS_AXIS] = cost_values
    if some_values is not None:
        axes[SWAP_COST_SOME_AXIS] = some_values
    if zc_ms_values is not None:
        axes[ZRAM_COMPRESS_MS_AXIS] = zc_ms_values
    if zc_incomp_values is not None:
        axes[ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS] = zc_incomp_values
    if zc_some_values is not None:
        axes[ZRAM_COMPRESS_SOME_AXIS] = zc_some_values
    if comp_values is not None:
        axes[group_compressibility_axis(compressibility_group)] = comp_values
    if lmkd_adj_values is not None:
        axes[LMKD_MIN_ADJ_AXIS] = lmkd_adj_values
    if lmkd_timeout_values is not None:
        axes[LMKD_KILL_TIMEOUT_AXIS] = lmkd_timeout_values
    if lmkd_heaviest_values is not None:
        axes[LMKD_KILL_HEAVIEST_AXIS] = lmkd_heaviest_values

    grid = run_memcg_global_grid(
        base_groups,
        members_factory,
        steps,
        axes,
        config=config,
        link=link,
        free_kb=free_kb,
        max_points=max_points,
    )
    base_link = link if link is not None else GlobalLinkConfig()
    rows = tuple(
        _row_from_point(
            point,
            base_link,
            compressibility_group=compressibility_group,
            base_group_compressibility=base_group_c,
        )
        for point in grid.points
    )
    return MemcgGlobalCostBenefitReport(
        grid=grid,
        low_kb=lows,
        protect_low=protects,
        rows=rows,
        compress_ms_per_mb=cost_values if cost_values is not None else (),
        swap_cost_some_per_mb=some_values if some_values is not None else (),
        zram_compress_ms_per_mb=zc_ms_values if zc_ms_values is not None else (),
        zram_compress_incompressible_ms_per_mb=(
            zc_incomp_values if zc_incomp_values is not None else ()
        ),
        zram_compress_some_per_compress_ms=(
            zc_some_values if zc_some_values is not None else ()
        ),
        compressibility_group=compressibility_group,
        group_compressibility=comp_values if comp_values is not None else (),
        lmkd_min_adj=lmkd_adj_values if lmkd_adj_values is not None else (),
        lmkd_kill_timeout_ms=(
            lmkd_timeout_values if lmkd_timeout_values is not None else ()
        ),
        lmkd_kill_heaviest=(
            lmkd_heaviest_values if lmkd_heaviest_values is not None else ()
        ),
    )
