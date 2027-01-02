"""整机水位 × cgroup 限额联动层的 what-if 扫描（`link.min_kb / link.low_kb / link.protect_low / link.compress_ms_per_mb / link.swap_cost_some_per_mb / link.zram_compress.<字段> / link.lmkd.<字段> / group.<组名>.low_kb / group.<组名>.compressibility` → 指标表 / 主效应 / 交互表 / 帕累托前沿 / 评分）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.9 节（4.8 的联调模型 + 4.3 的 what-if 方法）。

`memcg_global.MemcgGlobalLink` 只能一次回放一组整机联动配置（走查 AH ~ AN 手算）；真机调参时更常问的是
「整机 low 水位设 400 还是 500 还是 600？」「`memory.low` 保护开 / 关对每组各挨多少刀的影响？」「把后台组的
`memory.low` 从 0 调到 600 能不能让整机回收转去找前台组？」本模块把这类问题做成可单测的笛卡尔积扫描
（内核仍是 `MemcgGlobalLink`，`run_memcg_global_grid` 逐点新建成员账本后回放同一 `steps`）：

- 轴（axis）是「参数名 → 取值序列」，支持三种写法：
  - `link.<GlobalLinkConfig 字段>`：`min_kb`（整机 min 水位）、`low_kb`（整机 low 水位，要求 `low_kb >= min_kb`）、
    `protect_low`（bool 轴：`True` = 全局回收遵守各组 `memory.low`；`False` = 忽略各组 low_kb）、
    `compress_ms_per_mb` / `swap_cost_some_per_mb`（整机换出代价系数，非负；前者只改 CPU 耗时账本
    `global_compress_ms`，后者经 `sys_psi.add_some` 改写整机 some 与峰值）；
  - `link.zram_compress.<ZramCompressConfig 字段>`（7.27）：整机回收阶梯二的非线性 zram 压缩配置
    `compress_ms_per_mb / incompressible_ms_per_mb / decompress_ms_per_mb / copy_ms_per_mb / order / some_per_compress_ms`
    （`order ∈ {"adj", "cost"}`）；**要求基准 `link.zram_compress` 非 None**，否则 `ValueError`
    （`link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）`）。`compress_ms_per_mb` /
    `incompressible_ms_per_mb` / `some_per_compress_ms` 只改非线性耗时 `global_zram_compress_ms` 与 some 反馈（回收行为
    不变）；`decompress_ms_per_mb` / `copy_ms_per_mb` / `order` 在整机层不生效（整机回收没有换入模型、供体顺序仍是
    `(−excess, 组配置顺序)`、组内成员仍是 `(−oom_score_adj, pid)`，见 knowledge/04 4.11 / 4.12 边界）；
  - `link.lmkd.<LinkLmkdConfig 字段>`（7.30）：整机补不满 min 水位时 LMKD 兜底杀进程的配置
    `min_adj / kill_timeout_ms / kill_heaviest`（`kill_heaviest` 是 bool 轴）；**要求基准 `link.lmkd` 非 None**，否则
    `ValueError`（`link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`）。换出的 `LinkLmkdConfig` 走
    `validate_link_lmkd_config`（`min_adj 必须在 [0, 1000] 之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`）；
    三条轴直接改「杀谁 / 冷却多久 / 杀几下」：基线 `link.lmkd=None` 时网格照旧不杀进程（`lmkd_kills=0`）；
  - `group.<组名>.low_kb` / `group.<组名>.compressibility`：某组的 `memory.low` 软保护线（默认 0）或组级可压缩页比例
    c（默认 1.0，7.27；c ∈ (0, 1]，只在基准 `link.zram_compress` 非 None 时影响整机回收的 `r_eff` 与非线性耗时，
    `zram_compress=None` 时纯空转）；组名必须出现在 `base_groups` 里，否则 `ValueError`。
    组内限额 `high_kb / max_kb / oom_group` 不是本模块的轴（它们属于 `memcg_whatif.py`；组内回收对整机水位的影响
    已经体现在整机回收前的 `sim.free_kb` 里，要看它们请用 `memcg_whatif`）。
- `run_memcg_global_grid(base_groups, members_factory, steps, axes, *, config=None, link=None, free_kb=0, max_points=256)`
  对每个组合：`apply_global_axes`（frozen `replace`，不改原对象）→ `members_factory()` 新建一份 `MemcgMember`
  账本 → `MemcgGlobalLink(...).run(steps)` → 把 `summary()` 扁平化成指标字典（`flatten_global_link_summary`）并补
  3 个派生指标 `free_floor_kb`（全程宿主空闲最低点）/ `under_min_peak_kb`（全程 `under_min_kb` 最大值）/
  `protected_steps_total`（全程受保护组的「组·步」数 = Σ 每步 `len(protected_groups)`），同时记录 `under_min_kb > 0`
  的步序号（`MemcgGlobalWhatIfPoint.under_min_steps`，1-based）；
- `MemcgGlobalWhatIfPoint` 的指标命名（在 `flatten_memcg_summary` 的 `steps / free_kb / zram_used_kb / zram_peak_kb /
  group.<组名>.<组内字段> / *_total` 之上追加整机联动的键）：
  - 整机累计：`global_reclaimed_file_kb / global_swapped_kb / global_ok_steps / global_kswapd_steps /
    global_direct_steps / under_min_steps / global_min_kb / global_low_kb / protect_low`；
  - 整机 LMKD 兜底（7.30 进扁平化）：`lmkd_kills`（累计击杀成员数）/ `lmkd_blocked_steps`（被冷却挡住或没候选的步数）/
    `lmkd_blocked_reason_counts.kill_timeout` 与 `lmkd_blocked_reason_counts.no_victim`（按原因分列，未出现的原因记 0；
    `lmkd=None` 时全 0）；`lmkd_killed_pids`（列表）与 `lmkd_blocked_reason_counts`（原字典）仍不进扁平化指标（`summary`
    只放标量，才能直接喂 `pareto / score`）——7.32 起改由**点级明细字段**承载（见下）；
  - 整机换出代价：`global_compress_ms`（换出压缩 CPU 耗时合计 ms）/ `global_swap_cost_some`（换出叠加到整机 some
    的增量合计百分点）/ `global_compress_ms_per_mb / global_swap_cost_some_per_mb`（本点两个系数快照）；
    `global_zram_compress_ms / global_zram_compress_cost_some`（7.26：非线性 zram 压缩耗时合计 ms 与对应
    some 增量合计百分点；回放底座未配置 `link.zram_compress` 时恒 0.0；7.27 起可用 `link.zram_compress.*` 轴扫这套配置）；
  - 整机 PSI：`sys_psi_some_avg10 / sys_psi_full_avg10 / sys_psi_peak_some_avg10 / sys_psi_peak_full_avg10`；
  - 供体计数：`global_donor_steps.<组名>`（该组被整机回收动过的步数）与 `global_donor_steps_total`（Σ 各组）；
  - 派生：`free_floor_kb / under_min_peak_kb / protected_steps_total`，以及 `first_under_min_step`（首次
    `under_min_kb > 0` 的 1-based 步号，没有则 None——与 `memcg_whatif` 的 `first_oom_kill_step` 同口径）；
  - 注意 `swapped_kb_total / reclaimed_file_kb_total` 等 `*_total` 仍是**组内**回收的合计（来自 `sim.summary()`），
    整机回收的账看 `global_*` 键；整机回收不回写组快照与组 PSI（见 knowledge/04 4.8 边界）；
  - **点级 LMKD 击杀明细（7.32，不进 `summary` 的非标量口径）**：`MemcgGlobalWhatIfPoint` 末尾追加三个带默认值的
    字段——`lmkd_killed_pids`（按击杀顺序的 pid 元组）/ `lmkd_blocked_reason_counts`（原因 → 次数**原字典**，只含
    真实出现过的原因，不补 0）/ `lmkd_kill_records`（该点全部 `GlobalLinkKill` 记录按步序 + 击杀序的元组，每条含
    `ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`）；`lmkd=None` 或没杀没被挡时恒 `()` / `{}` / `()`。
    `MemcgGlobalWhatIfResult` 提供 `killed_pids(params)` / `blocked_reason_counts(params)`（返回 dict 副本）/
    `kill_records(params)`（都委托 `find(params)`）与 `detail_rows()`（按 `points` 顺序把明细展开成表格行：
    `{**点参数, lmkd_kills, lmkd_killed_pids（list 副本）, lmkd_blocked_reason_counts（dict 副本）, lmkd_kill_records
    （kill_record_dict 列表）}`，与只出标量指标的 `rows(metrics)` 互补、互不修改内部状态）；
  - **跨点汇总视图（7.33，按 pid 聚合 / 击杀时间轴，闭合 7.32 报告遗留「明细缺跨点汇总视图」）**：7.32 的明细是
    「逐点 / 逐行」展开的，看不出一张网格里「哪个 pid 反复被杀、每个时间点各杀了几刀」。`kills_by_pid()` 把全部点的
    `lmkd_kill_records` 按 pid 聚合：`pid → {pid, name, group, oom_score_adj, kills, freed_kb_total, ts_ms}`（键序 =
    `KILLS_BY_PID_KEYS`，pid 按在网格里**首次被杀的先后**插入；`name / group / oom_score_adj` 取首次出现值；`kills` =
    跨点累计击杀次数——同一网格点内一个 pid 至多被杀一次，所以也等于杀过它的网格点数；`freed_kb_total` = 释放量合计 kB；
    `ts_ms` = 每次击杀时间戳按网格顺序 + 击杀序的元组，跨点重复出现时保留重复）；`kill_timeline()` 按 `ts_ms` 升序汇总：
    每条 `{ts_ms, kills, freed_kb_total, pids, points}`（键序 = `KILL_TIMELINE_KEYS`；`kills` / `freed_kb_total` 是该 ts 上
    跨全部点的合计；`pids` 是**去重保序**的 pid 元组；`points` 是该 ts 上有击杀的网格点数，同一点同一步连杀多刀只算 1 点）。
    两个视图由模块级纯函数 `aggregate_kills_by_pid(point_kills)` / `aggregate_kill_timeline(point_kills)` 实现（入参是
    「每点一个击杀序列」的任意可迭代对象，便于单测与复用）；没有任何击杀时 `{}` / `[]`；每次都返回全新字典 / 列表；
    不改 `summary` / `_row_summary` / `pareto` / `score` 的标量口径，也不改 `detail_rows()`；
  - **子网格过滤与按点归属（7.34，闭合 7.33 报告遗留「无按参数过滤子网格视图 / 跨点视图不记哪个点杀的」）**：
    `MemcgGlobalWhatIfResult.subset(criteria=None, **kwargs)` 按轴取值过滤出**子网格**——返回新的
    `MemcgGlobalWhatIfResult`（`axis_names` 原样保留、`axis_values` 收窄为该轴在子网格里实际出现过的取值（仍按原顺序）、
    `points` 保持原网格顺序并复用不可变点对象；原结果不被修改）；`criteria`（`轴名 → 取值` 映射）与关键字参数都可
    使用（如 `subset(**{"link.lmkd.min_adj": 800})`），轴名先经 `canonical_global_axis_name` 归一；报错都是 `ValueError`：
    条件为空（`subset 至少需要一个轴条件`）、轴名无法解析 / 轴不属于本网格（`未知轴 ...`）、取值不在该轴取值序列里
    （`轴 ... 的取值 ... 不在本网格里（可选: [...]）`）、过滤后没有任何点（`按条件 {...} 过滤后没有任何点`）。子网格上
    `find / values / marginal / pivot / pivot3 / pivot_n / best / pareto / score / rows / killed_pids / blocked_reason_counts /
    kill_records / detail_rows / kills_by_pid / kill_timeline / kill_attribution` 全部照常可用，`kills_by_pid()` /
    `kill_timeline()` 自动只统计子网格里的点。`kill_attribution()` 给出逐条击杀的**按点归属明细**：把每个点的
    `lmkd_kill_records` 摊成 `{**point.params, **kill_record_dict(kill)}` 行（键序 = 该点轴参数 → `KILL_RECORD_KEYS`
    （`ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`）），顺序 = `points` 顺序 + 点内击杀顺序；
    没有击杀 → `[]`；每次返回全新的字典 / 列表；
  - **阻断原因跨点分布与归属（7.35，闭合 7.34 报告遗留「阻断原因 `lmkd_blocked_reason_counts` 无跨点合计 / 分布视图」）**：
    7.32 的阻断原因字典是「逐点」的，7.33 / 7.34 的跨点视图只覆盖击杀、不覆盖被挡步数。`blocked_reasons()` 把全部点的
    `lmkd_blocked_reason_counts` 按原因聚合：`原因 → {reason, steps, points, max_per_point, share}`（键序 =
    `BLOCKED_BY_REASON_KEYS`，原因按在网格里**首次出现**的先后插入；`steps` = 跨点累计被挡次数、`points` = 出现过该原因的
    网格点数、`max_per_point` = 单点最大次数、`share` = 该原因占全部阻断次数的比例 `round(steps / total, 6)`；
    次数 <= 0 的条目忽略）；`blocked_reason_attribution()` 给出逐条（点 × 原因）的归属明细：
    `{**point.params, "reason", "blocked_steps"}`（键序 = 该点轴参数 → `BLOCKED_REASON_ROW_KEYS`，顺序 = `points` 顺序 +
    点内原因首次出现顺序，只出次数 > 0 的原因）；两个视图由模块级纯函数 `aggregate_blocked_reasons(point_blocked)` 实现
    （入参是「每点一个 原因 → 次数 映射」的任意可迭代对象）；没有任何阻断时 `{}` / `[]`；每次返回全新字典 / 列表；
    不改 `summary` / `pareto` / `score` / `detail_rows()`；
  - **跨点视图导出（7.36，闭合 7.35 报告遗留「跨点视图无 JSON / CSV 导出」）**：`MemcgGlobalWhatIfResult.export(kind, *,
    fmt="json", indent=2)` 把 5 张跨点视图（`kills_by_pid / kill_timeline / kill_attribution / blocked_reasons /
    blocked_reason_attribution`，即同名方法）导出成文本——`fmt="json"` 为记录数组（元组 → 列表、原生类型与键序保留，
    默认 2 空格缩进、末尾 `\n`，空视图 `"[]\n"`）；`fmt="csv"` 为首行表头 + 每条记录一行（`\n` 换行、最少引号、
    单元格 `None → ""` / `bool → true|false` / tuple·list → `|` 连接如 `ts_ms 0|0|1000`、`pids 101|102`；三张固定口径
    视图用固定表头，两张归属明细按记录键首次出现顺序推导列、空明细只剩归属尾键）。实现是 `memcg_global_export.py`
    的纯函数（`VIEW_KINDS / EXPORT_FORMATS / view_records / view_columns / encode_cell / export_view / export_json /
    export_csv / export_all_views / export_result_view`），只读、不写文件、不碰模拟器，不改 `summary / pareto /
    score / detail_rows()`；子网格 `subset()` 上同名导出只含子网格的点，`lmkd=None` 时导出空视图文本；
  - **跨点网格的区间 / 多取值切片（7.37，闭合 7.36 遗留「`subset` 只支持等值切片，不支持区间 / 多取值集合」）**：
    `MemcgGlobalWhatIfResult.slice_grid(criteria=None, **kwargs)` 是 `subset()` 的推广——条件仍是「轴 → 取值」，
    但取值除了标量等值，还接受多取值集合（`list / tuple / set / frozenset`，内部 OR）、`range`（Python 半开区间，
    可带步长 / 负步长）与 `AxisWindow` 区间（显式 `lo / hi`、默认两端闭、`None` 表示该端不设界）；多轴之间仍是 AND。
    返回**新的** `MemcgGlobalWhatIfResult`（`axis_names` 原样保留、`axis_values` 收窄为该轴在子网格里实际出现过的取值
    且保持原顺序、`points` 保持原网格顺序并复用不可变点对象；原结果不被修改），子网格上 `find / values / marginal /
    pivot / pivot_n / pareto / score / rows / 详情 / 跨点视图 / export / subset / slice_grid` 全部照常可用。实现是
    `memcg_global_slice.py` 的纯函数（`AxisWindow` / `spec_matches` / `slice_points`，只依赖 `whatif_query.format_params`，
    不 import whatif 避免循环依赖）；`range` 与 `AxisWindow` 只匹配非 bool 数值取值（bool / 字符串轴匹配不到会报
    `没有匹配任何取值`），报错文案见该模块 docstring 与 knowledge/04 4.22；
  - **跨点视图的阻断原因 × 参数轴透视（7.38，闭合 7.37 遗留「阻断原因按参数列透视表未做」）**：
    `MemcgGlobalWhatIfResult.blocked_reason_pivot(axes)` 把阻断原因计数按参数轴取值做成透视表——`axes` 是非空轴名
    序列（如 `["link.lmkd.min_adj"]` 或 `["link.lmkd.min_adj", "link.lmkd.kill_timeout_ms"]`，按给定顺序做列展开、
    第 1 个轴最外层、每轴按 `axis_values` 顺序）；返回 `原因 → {轴取值元组 → 阻断次数合计}`：外层原因键只含出现过的
    原因、按首次出现先后（与 `blocked_reasons()` 的键序一致），内层对**每一列**都有一格（该列没有阻断补 0），
    单元格 = 该原因在该列上所有点的阻断次数合计（`int`）。没有任何阻断 → `{}`；只读、每次新建嵌套字典；报错文案见
    `memcg_global_reason_pivot.py` docstring 与 knowledge/04 4.23；实现是 `memcg_global_reason_pivot.py` 的纯函数
    `pivot_blocked_reasons`（只依赖 `whatif_query.require_axis`，不 import whatif 避免循环依赖）；
  - **阻断原因透视表的 JSON / CSV 导出（7.39，闭合 7.38 报告遗留「导出层不含 7.38 新增的透视」）**：
    `MemcgGlobalWhatIfResult.export_blocked_reason_pivot(axes, *, fmt="json", indent=2)` 把 `blocked_reason_pivot(axes)` 的
    透视表导出成文本——先把透视表按「原因序（外层插入顺序）× 列序（内层插入顺序）」摊平成记录
    `{"reason": 原因, <轴名>: 取值, ..., "count": 计数}`（键序 = `("reason", *axes, "count")`、元组取值 → 列表）；
    `fmt="json"` 为记录数组（原生类型保留、`ensure_ascii=False`、默认 2 空格缩进、末尾 `\n`，空透视表 `"[]\n"`）；
    `fmt="csv"` 为首行表头 `reason,<轴 1>,...,<轴 n>,count` + 每条记录一行（`\n` 换行、最少引号、`None → ""`、
    `bool → true|false`、tuple·list → `|` 连接，空透视表只剩表头）；`axes` 校验与报错沿用 `blocked_reason_pivot`
    （单个字符串 / bytes / 映射 / 空序列 / 未知轴 / 无法解析轴 / 归一后重复），表头与列名用归一后的规范轴名
    （`canonical_global_axis_name`）；实现是 `memcg_global_export.py` 的纯函数（`pivot_columns / pivot_records /
    export_pivot_json / export_pivot_csv / export_pivot`），只读、不写文件、不碰模拟器；子网格 `subset() / slice_grid()`
    上只含子网格的列与阻断，`lmkd=None` / 零阻断时导出空透视表文本；不改 5 视图 `export(kind)`；
- `MemcgGlobalWhatIfResult` 提供 `find / values / best / marginal / pivot / pivot3 / pivot_n / pareto / score / rows`，
  实现全部委托公共模块 `whatif_query.py`（与 `memcg_whatif` / `lmkd_whatif` 共用同一份实现，见 knowledge/12 7.15 节）；
  7.34 另加 `subset`（模块级 `select_subgrid`）与 `kill_attribution`；7.35 另加 `blocked_reasons`（模块级
  `aggregate_blocked_reasons`）与 `blocked_reason_attribution`；7.36 另加 `export`（模块级 `memcg_global_export`）；
  7.37 另加 `slice_grid`（模块级 `memcg_global_slice.slice_points`）；7.38 另加 `blocked_reason_pivot`
  （模块级 `memcg_global_reason_pivot.pivot_blocked_reasons`）；7.39 另加 `export_blocked_reason_pivot`
  （模块级 `memcg_global_export.export_pivot`）。

约束（都会抛 `ValueError`，信息里带出错的轴或组合）：
- `axes` 不能为空；每个轴的取值不能为空；轴名归一后不能重复；总点数不能超过 `max_points`（默认 256）；
- 轴名无法识别、`GlobalLinkConfig` 字段名不认识、`ZramCompressConfig` 字段名不认识、`LinkLmkdConfig` 字段名不认识、
  组名不在 `base_groups` 里、组轴字段不是 `low_kb / compressibility`；
- 某个组合本身非法（如 `link.low_kb < link.min_kb`、`link.min_kb=-1`、`link.protect_low=1`、`group.bg.low_kb=-1`、
  `group.fg.compressibility=0`、`link.zram_compress.order="bad"`、扫 `link.zram_compress.*` 但基准 `link.zram_compress=None`、
  扫 `link.lmkd.*` 但基准 `link.lmkd=None`、`min_adj` 越界 / `kill_timeout_ms` 为负 / `kill_heaviest` 非 bool）时，
  异常信息以 `参数组合 {...} 非法:` 开头，保留原始 `ValueError` 说明作为 `__cause__`。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field, fields, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from .memcg_global import GlobalLinkConfig, GlobalLinkKill, LinkLmkdConfig, MemcgGlobalLink
from .memcg_global_export import export_pivot, export_result_view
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
    narrow_axis_values,
    normalize_filter,
    normalize_where,
)
from .memcg_global_reason_pivot import pivot_blocked_reasons
from .memcg_global_slice import slice_points
from .memcg_whatif import flatten_memcg_summary
from .zram_compress import ZramCompressConfig
from .whatif_query import (
    best_point,
    find_point,
    format_params,
    marginal as marginal_query,
    pareto as pareto_query,
    pivot as pivot_query,
    pivot3 as pivot3_query,
    pivot_n as pivot_n_query,
    rows as rows_query,
    score as score_query,
    top_points,
    top_points_by_group,
    top_points_multi,
    values as values_query,
)

LINK_AXIS_PREFIX = "link."
# 嵌套 zram 压缩配置的轴前缀（7.27：link.zram_compress.<ZramCompressConfig 字段>，要求基准 link.zram_compress 非 None）
ZRAM_COMPRESS_AXIS_PREFIX = "link.zram_compress."
# 嵌套 LMKD 兜底配置的轴前缀（7.30：link.lmkd.<LinkLmkdConfig 字段>，要求基准 link.lmkd 非 None）
LMKD_AXIS_PREFIX = "link.lmkd."
GROUP_AXIS_PREFIX = "group."

# GlobalLinkConfig 中可作为轴的字段（嵌套的 psi / zram_compress 配置不是直接轴：psi 不扫、zram_compress 走 link.zram_compress.<字段>）
LINK_AXIS_FIELDS = frozenset(
    {
        "min_kb",
        "low_kb",
        "protect_low",
        "compress_ms_per_mb",
        "swap_cost_some_per_mb",
    }
)
# ZramCompressConfig 中可作为轴的字段（7.27，由 dataclass 字段自动推导：五系数 + order）
ZRAM_COMPRESS_FIELDS = frozenset(f.name for f in fields(ZramCompressConfig))
# LinkLmkdConfig 中可作为轴的字段（7.30，由 dataclass 字段自动推导：min_adj / kill_timeout_ms / kill_heaviest）
LMKD_FIELDS = frozenset(f.name for f in fields(LinkLmkdConfig))
# LMKD 兜底被挡住 / 没候选的原因（与 memcg_global 的 blocked_reason 取值同口径；扁平化成固定两列，缺省 0）
LMKD_BLOCKED_REASONS = ("kill_timeout", "no_victim")
# 组轴：memory.low 与组级可压缩页比例 compressibility（7.27）；组内 high_kb / max_kb / oom_group 归 memcg_whatif 管
GLOBAL_GROUP_FIELDS = frozenset({"low_kb", "compressibility"})

# MemcgGlobalLink.summary() 里 sim.summary() 之外的整机联动键（原样搬进扁平化指标）
GLOBAL_SUMMARY_KEYS = (
    "global_reclaimed_file_kb",
    "global_swapped_kb",
    "global_ok_steps",
    "global_kswapd_steps",
    "global_direct_steps",
    "under_min_steps",
    "global_min_kb",
    "global_low_kb",
    "protect_low",
    "sys_psi_some_avg10",
    "sys_psi_full_avg10",
    "sys_psi_peak_some_avg10",
    "sys_psi_peak_full_avg10",
    "global_compress_ms",
    "global_swap_cost_some",
    "global_compress_ms_per_mb",
    "global_swap_cost_some_per_mb",
    "global_zram_compress_ms",
    "global_zram_compress_cost_some",
    # 7.30：LMKD 兜底标量指标（`lmkd_blocked_reason_counts` 是字典、`lmkd_killed_pids` 是列表，由 flatten 拆成固定列）
    "lmkd_kills",
    "lmkd_blocked_steps",
)

# 派生指标（不在扁平化 summary 里）
DERIVED_METRICS = ("first_under_min_step",)

# 7.32：点级 LMKD 击杀明细字段名（非标量，不进扁平化 summary / pareto / score；`detail_rows()` 展开成可 JSON 化的副本）
LMKD_DETAIL_KEYS = ("lmkd_killed_pids", "lmkd_blocked_reason_counts", "lmkd_kill_records")

# 7.33：跨点汇总视图（按 pid 聚合 / 击杀时间轴）的条目键序：
#   - `kills_by_pid()` 的值字典：pid → 条目（键序固定如下；`ts_ms` 是每次击杀时间戳的元组）；
#   - `kill_timeline()` 的每条：按 ts_ms 升序（`pids` 去重保序元组、`points` 是该 ts 上有击杀的网格点数）。
KILLS_BY_PID_KEYS = (
    "pid",
    "name",
    "group",
    "oom_score_adj",
    "kills",
    "freed_kb_total",
    "ts_ms",
)
KILL_TIMELINE_KEYS = ("ts_ms", "kills", "freed_kb_total", "pids", "points")

# 7.34：`kill_record_dict` 的 7 个击杀记录键序（`kill_attribution()` 每行 = 该点轴参数 + 这 7 键）
KILL_RECORD_KEYS = (
    "ts_ms",
    "group",
    "pid",
    "name",
    "oom_score_adj",
    "freed_kb",
    "reason",
)

# 7.35：阻断原因跨点分布视图（按原因聚合 / 按原因归属）的条目键序：
#   - `blocked_reasons()` 的值字典：原因 → 条目（`share` = 该原因占全部阻断次数的比例，round 6 位）；
#   - `blocked_reason_attribution()` 每行 = 该点轴参数 + 这 2 个归属键。
BLOCKED_BY_REASON_KEYS = ("reason", "steps", "points", "max_per_point", "share")
BLOCKED_REASON_ROW_KEYS = ("reason", "blocked_steps")

DEFAULT_MAX_POINTS = 256


def parse_global_axis(name: str) -> Tuple[str, str, str]:
    """解析整机联动轴名，返回 `(kind, group, field)`。

    - `link.<字段>` → `("link", "", <min_kb|low_kb|protect_low|compress_ms_per_mb|swap_cost_some_per_mb>)`；
    - `link.zram_compress.<字段>` → `("zram_compress", "", <ZramCompressConfig 字段>)`（7.27：`compress_ms_per_mb /
      incompressible_ms_per_mb / decompress_ms_per_mb / copy_ms_per_mb / order / some_per_compress_ms`）；
    - `link.lmkd.<字段>` → `("lmkd", "", <min_adj|kill_timeout_ms|kill_heaviest>)`（7.30）；
    - `group.<组名>.low_kb` / `group.<组名>.compressibility` → `("group", <组名>, <low_kb|compressibility>)`；
    - 其他写法 → `ValueError`。
    """
    if not isinstance(name, str) or not name:
        raise ValueError(f"轴名必须是非空字符串，收到 {name!r}")
    if name.startswith(LINK_AXIS_PREFIX):
        rest = name[len(LINK_AXIS_PREFIX):]
        if rest.startswith("zram_compress."):
            field = rest[len("zram_compress."):]
            if field not in ZRAM_COMPRESS_FIELDS:
                raise ValueError(
                    f"未知的 ZramCompressConfig 轴字段: {name}（支持 link.zram_compress.compress_ms_per_mb、"
                    f"incompressible_ms_per_mb、decompress_ms_per_mb、copy_ms_per_mb、order 或 some_per_compress_ms）"
                )
            return "zram_compress", "", field
        if rest.startswith("lmkd."):
            field = rest[len("lmkd."):]
            if field not in LMKD_FIELDS:
                raise ValueError(
                    f"未知的 LinkLmkdConfig 轴字段: {name}（支持 link.lmkd.min_adj、kill_timeout_ms 或 kill_heaviest）"
                )
            return "lmkd", "", field
        if rest not in LINK_AXIS_FIELDS:
            raise ValueError(
                f"未知的 GlobalLinkConfig 轴字段: {name}（支持 link.min_kb、low_kb、protect_low、"
                f"compress_ms_per_mb、swap_cost_some_per_mb，或嵌套的 link.zram_compress.<字段> / link.lmkd.<字段>）"
            )
        return "link", "", rest
    if name.startswith(GROUP_AXIS_PREFIX):
        rest = name[len(GROUP_AXIS_PREFIX):]
        group, sep, field = rest.rpartition(".")
        if not sep or not group or field not in GLOBAL_GROUP_FIELDS:
            raise ValueError(
                f"未知的组轴: {name}（本模块支持 group.<组名>.low_kb 与 group.<组名>.compressibility）"
            )
        return "group", group, field
    raise ValueError(
        f"无法识别的轴名 {name!r}（支持 link.min_kb|low_kb|protect_low|compress_ms_per_mb|swap_cost_some_per_mb、"
        f"link.zram_compress.<字段>、link.lmkd.<字段>、group.<组名>.low_kb|compressibility）"
    )


def canonical_global_axis_name(name: str) -> str:
    """轴名的规范写法：`link.<字段>` / `link.zram_compress.<字段>` / `link.lmkd.<字段>` /
    `group.<组名>.<low_kb|compressibility>`。"""
    kind, group, field = parse_global_axis(name)
    if kind == "link":
        return f"{LINK_AXIS_PREFIX}{field}"
    if kind == "zram_compress":
        return f"{ZRAM_COMPRESS_AXIS_PREFIX}{field}"
    if kind == "lmkd":
        return f"{LMKD_AXIS_PREFIX}{field}"
    return f"{GROUP_AXIS_PREFIX}{group}.{field}"


def apply_global_axes(
    groups: Sequence[MemcgGroupConfig],
    link: GlobalLinkConfig,
    params: Mapping[str, Any],
) -> Tuple[Tuple[MemcgGroupConfig, ...], GlobalLinkConfig]:
    """按 `params`（轴名 → 值）替换整机联动配置、嵌套的 zram 压缩配置与各组 `low_kb / compressibility`，
    返回新的 `(groups, link)`，原对象不被修改。

    - `link.*` 轴写进 `GlobalLinkConfig`（`dataclasses.replace`，`__post_init__` 立即校验：`min_kb` / `low_kb` 为负、
      `low_kb < min_kb`、`protect_low` 非 bool、`compress_ms_per_mb` / `swap_cost_some_per_mb` 为负或 NaN 都会 `ValueError`）；
    - `link.zram_compress.*` 轴（7.27）：要求 `link.zram_compress` 非 None（否则 `ValueError`
      `link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）`），对 `replace(link.zram_compress, ...)`
      得到的 `ZramCompressConfig` 再走 `replace(link, zram_compress=...)` → `validate_zram_compress_config`（order 非法 /
      系数为负或 NaN → `ValueError`）；
    - `link.lmkd.*` 轴（7.30）：要求 `link.lmkd` 非 None（否则 `ValueError`
      `link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`），对 `replace(link.lmkd, ...)` 得到的
      `LinkLmkdConfig` 再走 `replace(link, lmkd=...)` → `validate_link_lmkd_config`（`min_adj` 越界 / `kill_timeout_ms`
      为负 / `kill_heaviest` 非 bool → `ValueError`）；
    - `group.<组名>.low_kb` / `group.<组名>.compressibility` 只替换该组的对应字段（为负 / c 不在 (0, 1] →
      `MemcgGroupConfig` 校验 `ValueError`）；组名不在 `groups` 里 → `ValueError`。
    """
    base_names = [g.name for g in groups]
    link_updates: Dict[str, Any] = {}
    zram_updates: Dict[str, Any] = {}
    lmkd_updates: Dict[str, Any] = {}
    group_updates: Dict[str, Dict[str, Any]] = {}
    for name, value in params.items():
        kind, group, field = parse_global_axis(name)
        if kind == "link":
            link_updates[field] = value
        elif kind == "zram_compress":
            zram_updates[field] = value
        elif kind == "lmkd":
            lmkd_updates[field] = value
        else:
            if group not in base_names:
                raise ValueError(f"未知的组: {group!r}（可用的组: {', '.join(base_names)}）")
            group_updates.setdefault(group, {})[field] = value
    if zram_updates:
        if link.zram_compress is None:
            raise ValueError(
                "link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）"
            )
        link_updates["zram_compress"] = replace(link.zram_compress, **zram_updates)
    if lmkd_updates:
        if link.lmkd is None:
            raise ValueError(
                "link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）"
            )
        link_updates["lmkd"] = replace(link.lmkd, **lmkd_updates)
    lk = replace(link, **link_updates) if link_updates else link
    out: List[MemcgGroupConfig] = []
    for g in groups:
        updates = group_updates.get(g.name)
        out.append(replace(g, **updates) if updates else g)
    return tuple(out), lk


def flatten_global_link_summary(summary: Mapping[str, Any]) -> Dict[str, Any]:
    """把 `MemcgGlobalLink.summary()` 扁平化成 `指标名 → 值` 字典（供 what-if 查询 / 评分 / 帕累托使用）。

    - 先复用 `memcg_whatif.flatten_memcg_summary`：`steps / free_kb / zram_used_kb / zram_peak_kb`、
      `group.<组名>.<组内字段>`（组内回收 / 组内 PSI，不含整机回收）、`*_total`（组内合计）；
    - 再搬入 `GLOBAL_SUMMARY_KEYS` 的 21 个整机联动键（`global_* / under_min_steps / global_min_kb /
      global_low_kb / protect_low / sys_psi_*` 四项 / `global_compress_ms / global_swap_cost_some` 与两个系数快照 /
      7.26 非线性 zram 两键 / 7.30 `lmkd_kills / lmkd_blocked_steps`）；
    - 供体计数拆成 `global_donor_steps.<组名>` 与合计 `global_donor_steps_total`；
    - LMKD 阻断原因（7.30）拆成固定两列 `lmkd_blocked_reason_counts.kill_timeout` 与
      `lmkd_blocked_reason_counts.no_victim`（未出现的原因记 0，`lmkd=None` 时两列均 0）；`lmkd_blocked_reason_counts`
      原字典与 `lmkd_killed_pids` 列表不进扁平化指标（非标量，不能进 pareto / score）；7.32 起点级明细字段
      `MemcgGlobalWhatIfPoint.lmkd_killed_pids / lmkd_blocked_reason_counts / lmkd_kill_records` 与 `detail_rows()`
      承载这些非标量明细（只含真实出现过的原因、不补 0）。
    """
    flat: Dict[str, Any] = flatten_memcg_summary(summary)
    for key in GLOBAL_SUMMARY_KEYS:
        flat[key] = summary[key]
    donor_steps = summary.get("global_donor_steps", {})
    donor_total = 0
    for name, count in donor_steps.items():
        flat[f"global_donor_steps.{name}"] = count
        donor_total += count
    flat["global_donor_steps_total"] = donor_total
    reason_counts = summary.get("lmkd_blocked_reason_counts") or {}
    for reason in LMKD_BLOCKED_REASONS:
        flat[f"lmkd_blocked_reason_counts.{reason}"] = reason_counts.get(reason, 0)
    for reason, count in reason_counts.items():
        if reason not in LMKD_BLOCKED_REASONS:
            flat[f"lmkd_blocked_reason_counts.{reason}"] = count
    return flat


def kill_record_dict(kill: GlobalLinkKill) -> Dict[str, Any]:
    """把一条 `GlobalLinkKill` 展开成普通字典（7.32：供 `detail_rows()` 输出可 JSON 化的击杀明细）。

    键序固定：`ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`（`reason` 恒 `lmkd_under_min`）。
    """
    return {
        "ts_ms": kill.ts_ms,
        "group": kill.group,
        "pid": kill.pid,
        "name": kill.name,
        "oom_score_adj": kill.oom_score_adj,
        "freed_kb": kill.freed_kb,
        "reason": kill.reason,
    }


def aggregate_kills_by_pid(
    point_kills: Iterable[Sequence[GlobalLinkKill]],
) -> Dict[int, Dict[str, Any]]:
    """跨点按 pid 聚合 LMKD 击杀（7.33；`MemcgGlobalWhatIfResult.kills_by_pid()` 与代价-收益报告的实现）。

    `point_kills`：每个网格点一个击杀序列（如 `[p.lmkd_kill_records for p in points]`），按网格顺序遍历。

    返回 `pid → 条目`（键序 = `KILLS_BY_PID_KEYS`：`pid / name / group / oom_score_adj / kills / freed_kb_total / ts_ms`）：

    - 外层 dict 按该 pid 在整个网格里**首次被杀的先后**插入（不是按 pid 排序）；
    - `name / group / oom_score_adj` 取该 pid 首次出现时的值；
    - `kills`：该 pid 跨网格被杀的次数——同一网格点内一个 pid 至多被杀一次（`MemcgMember.killed` 之后不会再被
      `lmkd.select_victim` 选中），所以它也等于「杀过它的网格点数」；
    - `freed_kb_total`：该 pid 每次击杀释放量（`GlobalLinkKill.freed_kb`）的合计 kB；
    - `ts_ms`：每次击杀时间戳按网格顺序 + 击杀序的**元组**（跨点重复出现时保留重复，长度恒等于 `kills`）。

    没有任何击杀（空输入 / 各点都没有记录）→ `{}`。每次调用都新建字典，改返回值不影响调用方。
    """
    entries: Dict[int, Dict[str, Any]] = {}
    stamps: Dict[int, List[int]] = {}
    for kills in point_kills:
        for kill in kills:
            entry = entries.get(kill.pid)
            if entry is None:
                entries[kill.pid] = {
                    "pid": kill.pid,
                    "name": kill.name,
                    "group": kill.group,
                    "oom_score_adj": kill.oom_score_adj,
                    "kills": 1,
                    "freed_kb_total": kill.freed_kb,
                    "ts_ms": (),
                }
                stamps[kill.pid] = [kill.ts_ms]
                continue
            entry["kills"] += 1
            entry["freed_kb_total"] += kill.freed_kb
            stamps[kill.pid].append(kill.ts_ms)
    for pid, entry in entries.items():
        entry["ts_ms"] = tuple(stamps[pid])
    return entries


def aggregate_kill_timeline(
    point_kills: Iterable[Sequence[GlobalLinkKill]],
) -> List[Dict[str, Any]]:
    """跨点按击杀时间戳 `ts_ms` 汇总 LMKD 击杀记录（7.33；`kill_timeline()` 的实现）。

    `point_kills`：每个网格点一个击杀序列（同上）。返回按 `ts_ms` **升序**的列表，每条键序 = `KILL_TIMELINE_KEYS`：

    - `ts_ms`：击杀发生的步时间戳（毫秒，来自 `GlobalLinkKill.ts_ms`）；
    - `kills`：该 ts 上跨全部网格点的击杀总次数；
    - `freed_kb_total`：该 ts 上释放量合计 kB；
    - `pids`：该 ts 上被杀 pid 的**去重保序**元组（按网格顺序 + 击杀序首次出现）；
    - `points`：该 ts 上有击杀的网格点数（同一个点在同一步连杀多刀只算 1 个点）。

    没有任何击杀 → `[]`。每次调用都新建列表与字典，改返回值不影响调用方。
    """
    buckets: Dict[int, Dict[str, Any]] = {}
    pid_order: Dict[int, List[int]] = {}
    seen: Dict[int, set] = {}
    point_sets: Dict[int, set] = {}
    for idx, kills in enumerate(point_kills):
        for kill in kills:
            bucket = buckets.get(kill.ts_ms)
            if bucket is None:
                bucket = {
                    "ts_ms": kill.ts_ms,
                    "kills": 0,
                    "freed_kb_total": 0,
                    "pids": (),
                    "points": 0,
                }
                buckets[kill.ts_ms] = bucket
                pid_order[kill.ts_ms] = []
                seen[kill.ts_ms] = set()
                point_sets[kill.ts_ms] = set()
            bucket["kills"] += 1
            bucket["freed_kb_total"] += kill.freed_kb
            if kill.pid not in seen[kill.ts_ms]:
                seen[kill.ts_ms].add(kill.pid)
                pid_order[kill.ts_ms].append(kill.pid)
            point_sets[kill.ts_ms].add(idx)
    out: List[Dict[str, Any]] = []
    for ts_ms in sorted(buckets):
        bucket = buckets[ts_ms]
        bucket["pids"] = tuple(pid_order[ts_ms])
        bucket["points"] = len(point_sets[ts_ms])
        out.append(bucket)
    return out


def aggregate_blocked_reasons(
    point_blocked: Iterable[Mapping[str, int]],
) -> Dict[str, Dict[str, Any]]:
    """跨点按阻断原因聚合 LMKD 被挡步数（7.35；`MemcgGlobalWhatIfResult.blocked_reasons()` 与代价-收益报告的实现）。

    `point_blocked`：每个网格点一个「原因 → 次数」映射（如 `[p.lmkd_blocked_reason_counts for p in points]`），
    按网格顺序遍历；次数 `<= 0` 的条目忽略（不建条目、不计入 `steps / points / max_per_point / share`）。

    返回 `原因 → 条目`（键序 = `BLOCKED_BY_REASON_KEYS`：`reason / steps / points / max_per_point / share`）：

    - 外层 dict 按该原因在整个网格里**首次出现**的先后插入（遍历点序、每点内按映射迭代序），不看原因名的字典序；
    - `steps`：该原因跨网格累计被挡次数（= 各点该原因次数之和）；
    - `points`：出现过该原因（次数 > 0）的网格点数；
    - `max_per_point`：单点最大次数；
    - `share`：该原因占全部阻断次数的比例 `round(steps / 全部原因 steps 之和, 6)`（保留 6 位小数；只有出现过阻断
      才会建条目，不会除零）。

    没有任何阻断（空输入 / 各点都是空映射）→ `{}`。每次调用都新建字典，改返回值不影响调用方。
    """
    entries: Dict[str, Dict[str, Any]] = {}
    total = 0
    for reasons in point_blocked:
        for reason, count in reasons.items():
            if count <= 0:
                continue
            entry = entries.get(reason)
            if entry is None:
                entries[reason] = {
                    "reason": reason,
                    "steps": count,
                    "points": 1,
                    "max_per_point": count,
                    "share": 0.0,
                }
            else:
                entry["steps"] += count
                entry["points"] += 1
                if count > entry["max_per_point"]:
                    entry["max_per_point"] = count
            total += count
    for entry in entries.values():
        entry["share"] = round(entry["steps"] / total, 6)
    return entries


def select_subgrid(
    points: Sequence[MemcgGlobalWhatIfPoint],
    axis_names: Sequence[str],
    axis_values: Mapping[str, Tuple[Any, ...]],
    criteria: Mapping[str, Any],
) -> Tuple[Tuple[MemcgGlobalWhatIfPoint, ...], Dict[str, Tuple[Any, ...]]]:
    """按轴取值过滤网格点并收窄轴取值（7.34；`MemcgGlobalWhatIfResult.subset()` 的实现）。

    - `criteria`：`轴名 → 取值`（轴名写法同 `parse_global_axis`，先经 `canonical_global_axis_name` 归一）；
    - 返回 `(kept_points, narrowed_axis_values)`：`kept_points` 保持 `points` 原顺序（点对象不可变，直接复用）；
      `narrowed_axis_values` 保留 `axis_names` 的全部轴（顺序不变），每个轴的取值元组收窄为「该轴在 `kept_points`
      里实际出现过的取值」，仍按原 `axis_values` 顺序（被过滤的轴只剩选中的那一个取值）；
    - 校验（都是 `ValueError`）：`criteria` 为空（`subset 至少需要一个轴条件`）；轴名无法解析（`parse_global_axis`
      的 `无法识别的轴名 ...`）或不属于本网格（`未知轴 ...（本网格的轴: ...）`）；取值不在该轴取值序列里
      （`轴 ... 的取值 ... 不在本网格里（可选: [...]）`）；过滤后没有任何点（`按条件 {...} 过滤后没有任何点`）。
    """
    if not criteria:
        raise ValueError("subset 至少需要一个轴条件")
    canon_criteria: Dict[str, Any] = {}
    for raw_name, value in criteria.items():
        canon = canonical_global_axis_name(raw_name)
        if canon not in axis_names:
            raise ValueError(
                f"未知轴 {raw_name!r}（本网格的轴: {', '.join(axis_names)}）"
            )
        if value not in axis_values[canon]:
            raise ValueError(
                f"轴 {raw_name!r} 的取值 {value!r} 不在本网格里"
                f"（可选: {list(axis_values[canon])!r}）"
            )
        canon_criteria[canon] = value
    kept = tuple(
        p
        for p in points
        if all(p.params.get(name) == value for name, value in canon_criteria.items())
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


@dataclass(frozen=True)
class MemcgGlobalWhatIfPoint:
    """网格里的一个整机联动参数组合及其回放结果。

    - `params`：规范轴名 → 本点取值；
    - `summary`：扁平化指标（`flatten_global_link_summary`）+ `free_floor_kb / under_min_peak_kb / protected_steps_total`
      （只含标量指标，可直接用于 `values / marginal / pivot / pareto / score`）；
    - `under_min_steps`：整机回收后 `free < min_kb`（`under_min_kb > 0`）的步序号（1-based）；
    - `lmkd_killed_pids`（7.32）：LMKD 兜底按击杀顺序的 pid 元组（= `summary()` 的 `lmkd_killed_pids` 列表元组化；
      `lmkd=None` 或没杀 → `()`）；
    - `lmkd_blocked_reason_counts`（7.32）：LMKD 阻断原因**原字典**（原因 → 次数，只含真实出现过的原因、不补 0；
      `lmkd=None` / 没被挡 → `{}`；与 `summary` 里固定两列 `lmkd_blocked_reason_counts.kill_timeout / .no_victim` 区分）；
    - `lmkd_kill_records`（7.32）：该点全部 `GlobalLinkKill` 记录（按步序 + 击杀序的元组；每条含
      `ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`，`lmkd=None` 或没杀 → `()`）。
    """

    params: Dict[str, Any]  # 规范轴名 → 本点取值
    summary: Dict[str, Any]  # 扁平化指标（flatten_global_link_summary）+ free_floor_kb / under_min_peak_kb / protected_steps_total
    under_min_steps: Tuple[int, ...] = ()  # 整机回收后 free < min_kb（under_min_kb > 0）的步序号（1-based）
    lmkd_killed_pids: Tuple[int, ...] = ()  # 7.32：LMKD 击杀顺序的 pid
    lmkd_blocked_reason_counts: Dict[str, int] = field(default_factory=dict)  # 7.32：LMKD 阻断原因原字典（不补 0）
    lmkd_kill_records: Tuple[GlobalLinkKill, ...] = ()  # 7.32：LMKD 击杀记录（按步序 + 击杀序）

    @property
    def first_under_min_step(self) -> Optional[int]:
        """首次整机回收后仍低于 min 水位的步序号（1-based）；全程没有缺口为 None。"""
        return self.under_min_steps[0] if self.under_min_steps else None


def metric_value(point: MemcgGlobalWhatIfPoint, name: str) -> Any:
    """取指标值：扁平化 summary 字段（含 `group.<组>.*` / `*_total` / `global_*` / `sys_psi_*` / `global_donor_steps.*` /
    `free_floor_kb` / `under_min_peak_kb` / `protected_steps_total`），或派生指标 `first_under_min_step`。"""
    if name == "first_under_min_step":
        return point.first_under_min_step
    if name in point.summary:
        return point.summary[name]
    raise ValueError(
        f"未知指标 {name!r}（可用扁平化 summary 字段、first_under_min_step）"
    )


@dataclass(frozen=True)
class MemcgGlobalWhatIfResult:
    """`run_memcg_global_grid` 的返回值：轴定义 + 每个组合的点 + 若干汇总查询（实现委托 `whatif_query.py` 公共层）。"""

    axis_names: Tuple[str, ...]
    axis_values: Dict[str, Tuple[Any, ...]]
    points: Tuple[MemcgGlobalWhatIfPoint, ...]

    def __len__(self) -> int:
        return len(self.points)

    def find(self, params: Mapping[str, Any]) -> MemcgGlobalWhatIfPoint:
        """按参数查唯一的点（可只给部分轴）。

        - 给了不属于本网格的轴 → `ValueError`；
        - 没有点匹配 → `KeyError`；
        - 匹配到多个点（部分匹配不唯一）→ `ValueError`，提示补全剩余轴。
        """
        return find_point(
            self.points, self.axis_names, params, canonicalize=canonical_global_axis_name
        )

    def values(self, metric: Any) -> List[Any]:
        """按 `points` 顺序列出各点的指标值（见 `metric_value`）。

        7.67：`metric` 还可传排序键表达式节点（十类，可任意嵌套，如 `avg_by(组轴, 指标)`、`kills - avg_by(组轴, 指标)`），
        委托 `whatif_query.values`：节点经 `_normalize_rank_key` + `_metric_column` 在整个 `points` 上取整列（折成指标名 →
        原始值、折成数值常量 → 每点同值、其余经 `sort_key_values` 得 `float` 列，`axis_getter` 用默认 `point_axis`）；
        指标名字符串走旧口径，报错文案逐字不变。
        """
        return values_query(self.points, metric, metric_value=metric_value)

    def best(self, metric: Any, *, minimize: bool = True) -> MemcgGlobalWhatIfPoint:
        """按数值指标找最优（最小 / 最大）的点；指标为 None 或非数值时 `ValueError`（并列取先出现的点）。

        7.66：`metric` 还可传排序键表达式节点（十类，可任意嵌套，如 `avg_by(组轴, 指标)`、`kills - avg_by(组轴, 指标)`、
        `quantile(...)`），委托 `whatif_query.best_point`：表达式先在整个 `points` 上经 `sort_key_values` 求一条逐点数值列再
        比较（`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
        """
        return best_point(
            self.points, metric, minimize=minimize, metric_value=metric_value
        )

    def marginal(self, axis: str, metric: Any) -> Dict[Any, float]:
        """单轴主效应：该轴每个取值下指标的算术均值（在其余所有轴的取值上平均）。

        7.67：`metric` 还可传排序键表达式节点（十类，可任意嵌套）：委托 `whatif_query.marginal`，先校验轴，再在整张
        `points` 上取节点列后逐点 `numeric_metric` 分桶求均值（`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，
        报错文案逐字不变。
        """
        return marginal_query(
            self.axis_names,
            self.axis_values,
            self.points,
            axis,
            metric,
            canonicalize=canonical_global_axis_name,
            metric_value=metric_value,
        )

    def pivot(self, axis_a: str, axis_b: str, metric: Any) -> Dict[Tuple[Any, Any], float]:
        """两轴交互表：`(axis_a 取值, axis_b 取值) → 指标均值`（按 `axis_values` 的顺序展开）。

        7.67：`metric` 还可传排序键表达式节点（委托 `whatif_query.pivot`：先校验两轴不同，再在整张 `points` 上取节点列后
        逐格求均值；`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
        """
        return pivot_query(
            self.axis_names,
            self.axis_values,
            self.points,
            axis_a,
            axis_b,
            metric,
            canonicalize=canonical_global_axis_name,
            metric_value=metric_value,
        )

    def pivot3(
        self, axis_a: str, axis_b: str, axis_c: str, metric: Any
    ) -> Dict[Tuple[Any, Any, Any], float]:
        """三轴交叉表：`(a 取值, b 取值, c 取值) → 指标均值`（其余轴取均值；键按 `axis_values` 顺序展开）。

        7.67：`metric` 还可传排序键表达式节点（委托 `whatif_query.pivot3`：先校验三轴互不相同，再在整张 `points` 上取
        节点列后逐格求均值；`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
        """
        return pivot3_query(
            self.axis_names,
            self.axis_values,
            self.points,
            axis_a,
            axis_b,
            axis_c,
            metric,
            canonicalize=canonical_global_axis_name,
            metric_value=metric_value,
        )

    def pivot_n(
        self, axes: Sequence[str], metric: Any
    ) -> Dict[Tuple[Any, ...], float]:
        """通用 N 轴交叉表：`(a 取值, …, n 取值) → 指标均值`（未选中的轴取均值；键按 `axis_values` 顺序展开）。

        `axes` 为非空轴名序列（1 个轴等价 `marginal`、2 个等价 `pivot`、3 个等价 `pivot3`）；轴须属于本网格且
        归一后不重复，否则 `ValueError`；未知指标 / 非数值指标同样 `ValueError`。

        7.67：`metric` 还可传排序键表达式节点（`axes` 校验之后委托 `whatif_query.pivot_n` 的 `_pivot_cells`：在整张
        `points` 上取节点列后逐格求均值；`axis_getter` 用默认 `point_axis`）；指标名字符串走旧口径，报错文案逐字不变。
        """
        return pivot_n_query(
            self.axis_names,
            self.axis_values,
            self.points,
            axes,
            metric,
            canonicalize=canonical_global_axis_name,
            metric_value=metric_value,
        )

    def pareto(
        self, metrics: Any, *, maximize: Any = ()
    ) -> List[MemcgGlobalWhatIfPoint]:
        """多指标帕累托前沿（默认所有指标越小越好，`maximize` 里的指标越大越好），保持网格顺序。

        定义与边界同 `memcg_whatif.MemcgWhatIfResult.pareto`（支配 = 所有指标不差且至少一个严格更优；
        指标向量完全相同的点只保留网格里最先出现的）。

        7.66：`metrics` 每项与 `maximize` 每项还可为排序键表达式节点（十类，可任意嵌套，如 `avg_by(组轴, 指标)`）：委托
        `whatif_query.pareto`，先经 `_normalize_rank_key` / `_maximize_key_set` 归一（`maximize` 可直接传单个节点；折成指标名的节点走
        指标名口径，折成数值常量的节点每点同值，其余节点经 `sort_key_values` 在整个 `points` 上求一条逐点数值列，默认
        `axis_getter = point_axis`）；指标名字符串走旧路径，报错文案逐字不变。
        """
        return pareto_query(
            self.points, metrics, maximize=maximize, metric_value=metric_value
        )

    def score(
        self,
        weights: Mapping[Any, float],
        *,
        maximize: Any = (),
    ) -> List[Tuple[MemcgGlobalWhatIfPoint, float]]:
        """多指标加权评分：每个指标先在网格内做 min–max 归一化到 `[0, 1]`，再按 `weights` 加权求和（越小越好）。

        7.66：`weights` 的键与 `maximize` 每项还可为排序键表达式节点（如 `avg_by(组轴, 指标)`；节点可哈希直接作键），委托
        `whatif_query.score`：归一后重复的权重键报 `weights 含有重复指标 ...`，`maximize` 可直接传单个节点；节点经
        `sort_key_values` 在整个 `points` 上求逐点数值列，其余打分规则与文案不变。
        """
        return score_query(
            self.points, weights, maximize=maximize, metric_value=metric_value
        )

    def rows(self, metrics: Sequence[Any]) -> List[Dict[str, Any]]:
        """展开成表格行：每行 = 各轴取值 + 指定指标（按 `points` 顺序）。

        7.67：`metrics` 每项还可为排序键表达式节点（十类，可任意嵌套）：委托 `whatif_query.rows`，含节点时逐列在整张
        `points` 上取整列再拼行，表达式列名（字典键）是归一后的指标名或 `describe_sort_key` 文本；全部是指标名时走旧行
        循环，报错时机与文案逐字不变。
        """
        return rows_query(self.points, metrics, metric_value=metric_value)

    # ---------- 7.32：点级 LMKD 击杀明细（非标量，不进扁平化 summary） ----------
    def _detail_point(self, params: Mapping[str, Any]) -> MemcgGlobalWhatIfPoint:
        """`killed_pids / blocked_reason_counts / kill_records` 的公共取点：委托 `find(params)`（可只给部分轴）。"""
        return self.find(params)

    def killed_pids(self, params: Mapping[str, Any]) -> Tuple[int, ...]:
        """按参数查点并返回该点 LMKD 击杀顺序的 pid 元组（`lmkd=None` / 没杀 → `()`）。

        报错同 `find(params)`：轴不属于本网格 `ValueError`、无匹配 `KeyError`、部分匹配不唯一 `ValueError`。
        """
        return self._detail_point(params).lmkd_killed_pids

    def blocked_reason_counts(self, params: Mapping[str, Any]) -> Dict[str, int]:
        """按参数查点并返回该点 LMKD 阻断原因原字典的**副本**（只含真实出现过的原因、不补 0；没被挡 → `{}`）。"""
        return dict(self._detail_point(params).lmkd_blocked_reason_counts)

    def kill_records(self, params: Mapping[str, Any]) -> Tuple[GlobalLinkKill, ...]:
        """按参数查点并返回该点全部 `GlobalLinkKill` 记录（按步序 + 击杀序的元组；没杀 → `()`）。"""
        return self._detail_point(params).lmkd_kill_records

    def detail_rows(self) -> List[Dict[str, Any]]:
        """按 `points` 顺序把每点的非标量 LMKD 明细展开成表格行（与只出标量指标的 `rows(metrics)` 互补）：

        `{**point.params, "lmkd_kills", "lmkd_killed_pids"（list 副本）, "lmkd_blocked_reason_counts"（dict 副本）,
        "lmkd_kill_records"（`kill_record_dict` 列表）}`；返回的都是副本，改返回值不影响 `points`。
        """
        out: List[Dict[str, Any]] = []
        for point in self.points:
            row: Dict[str, Any] = dict(point.params)
            row["lmkd_kills"] = point.summary.get("lmkd_kills", 0)
            row["lmkd_killed_pids"] = list(point.lmkd_killed_pids)
            row["lmkd_blocked_reason_counts"] = dict(point.lmkd_blocked_reason_counts)
            row["lmkd_kill_records"] = [
                kill_record_dict(kill) for kill in point.lmkd_kill_records
            ]
            out.append(row)
        return out

    # ---------- 7.33：跨点 LMKD 击杀汇总视图（按 pid 聚合 / 击杀时间轴） ----------
    def kills_by_pid(self) -> Dict[int, Dict[str, Any]]:
        """把全部点的 LMKD 击杀记录按 pid 聚合（7.33，跨点汇总视图）。

        返回 `pid → {pid, name, group, oom_score_adj, kills, freed_kb_total, ts_ms}`（键序 = `KILLS_BY_PID_KEYS`；
        pid 按网格里首次被杀的先后插入）；没有任何击杀 → `{}`。实现见 `aggregate_kills_by_pid`（每次新建字典）。
        """
        return aggregate_kills_by_pid(p.lmkd_kill_records for p in self.points)

    def kill_timeline(self) -> List[Dict[str, Any]]:
        """把全部点的 LMKD 击杀记录按 `ts_ms` 汇成击杀时间轴（7.33，跨点汇总视图）。

        返回按 `ts_ms` 升序的列表，每条 `{ts_ms, kills, freed_kb_total, pids, points}`（键序 =
        `KILL_TIMELINE_KEYS`；`pids` 去重保序、`points` = 该 ts 上有击杀的网格点数）；没有任何击杀 → `[]`。
        实现见 `aggregate_kill_timeline`（每次新建列表与字典）。
        """
        return aggregate_kill_timeline(p.lmkd_kill_records for p in self.points)

    # ---------- 7.34：子网格过滤（按轴取值）与逐条击杀的按点归属 ----------
    def subset(
        self,
        criteria: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> "MemcgGlobalWhatIfResult":
        """按轴取值过滤出子网格（7.34，闭合 7.33 遗留「无按参数过滤子网格视图」）。

        - `criteria`（`轴名 → 取值` 映射）与关键字参数都可用（关键字参数形式如
          `subset(**{"link.lmkd.min_adj": 800})`）；两边给同一个轴时以关键字参数为准；
        - 返回**新的** `MemcgGlobalWhatIfResult`：`axis_names` 原样保留；`axis_values` 收窄为该轴在子网格里实际
          出现过的取值（仍按原 `axis_values` 顺序；被过滤的轴只剩选中的那一个取值）；`points` 保持原网格顺序
          （点对象不可变，直接复用）；原结果对象不被修改；
        - 报错都是 `ValueError`：没有任何轴条件（`subset 至少需要一个轴条件`）、轴名无法解析 / 轴不属于本网格
          （`未知轴 ...`）、取值不在该轴取值序列里（`轴 ... 的取值 ... 不在本网格里（可选: [...]）`）、
          过滤后没有任何点（`按条件 {...} 过滤后没有任何点`）。实现见模块级 `select_subgrid`。
        """
        merged: Dict[str, Any] = {}
        if criteria is not None:
            merged.update(criteria)
        merged.update(kwargs)
        kept, narrowed = select_subgrid(
            self.points, self.axis_names, self.axis_values, merged
        )
        return MemcgGlobalWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    def kill_attribution(self) -> List[Dict[str, Any]]:
        """逐条 LMKD 击杀的按点归属明细（7.34，跨点视图补上「哪个点杀的」）。

        返回按 `points` 顺序 + 点内击杀顺序的列表，每行 `{**point.params, **kill_record_dict(kill)}`（键序 =
        该点的轴参数 → `KILL_RECORD_KEYS`：`ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`）；
        没有任何击杀 → `[]`。每次调用都新建字典与列表，改返回值不影响 `points` / 下一次调用。
        """
        out: List[Dict[str, Any]] = []
        for point in self.points:
            for kill in point.lmkd_kill_records:
                row: Dict[str, Any] = dict(point.params)
                row.update(kill_record_dict(kill))
                out.append(row)
        return out

    # ---------- 7.35：跨点 LMKD 阻断原因分布视图（按原因聚合 / 按原因归属） ----------
    def blocked_reasons(self) -> Dict[str, Dict[str, Any]]:
        """把全部点的 LMKD 阻断原因计数按原因聚合（7.35，跨点汇总视图；闭合 7.34 遗留「阻断原因无跨点合计 / 分布视图」）。

        返回 `原因 → {reason, steps, points, max_per_point, share}`（键序 = `BLOCKED_BY_REASON_KEYS`；原因按在网格里
        首次出现的先后插入；`share` = 该原因占全部阻断次数的比例，round 6 位）；没有任何阻断 → `{}`。
        实现见 `aggregate_blocked_reasons`（每次新建字典）。
        """
        return aggregate_blocked_reasons(
            p.lmkd_blocked_reason_counts for p in self.points
        )

    def blocked_reason_attribution(self) -> List[Dict[str, Any]]:
        """逐条（点 × 原因）的阻断归属明细（7.35，跨点视图补上「这个原因是在哪个参数组合上被挡的」）。

        按 `points` 顺序 + 点内 `lmkd_blocked_reason_counts` 迭代顺序（= 该原因在该点首次出现的步序），
        每行 `{**point.params, "reason", "blocked_steps"}`（键序 = 该点轴参数 → `BLOCKED_REASON_ROW_KEYS`），
        只出次数 > 0 的原因；没有任何阻断 → `[]`。每次调用都新建字典与列表，改返回值不影响 `points`。
        """
        out: List[Dict[str, Any]] = []
        for point in self.points:
            for reason, count in point.lmkd_blocked_reason_counts.items():
                if count <= 0:
                    continue
                row: Dict[str, Any] = dict(point.params)
                row["reason"] = reason
                row["blocked_steps"] = count
                out.append(row)
        return out

    # ---------- 7.36：跨点视图的 JSON / CSV 导出 ----------
    def export(self, kind: str, *, fmt: str = "json", indent: Optional[int] = 2) -> str:
        """把指定跨点视图导出为 JSON / CSV 文本（7.36，闭合 7.35 报告遗留「跨点视图无 JSON / CSV 导出」）。

        `kind` ∈ `VIEW_KINDS`（`kills_by_pid / kill_timeline / kill_attribution / blocked_reasons /
        blocked_reason_attribution`，即同名视图方法）；`fmt` ∈ `{"json", "csv"}`；JSON 默认 `indent=2`
        （`None` → 单行紧凑），CSV 忽略 `indent`。返回文本末尾带一个换行符、`ensure_ascii=False`；
        只读（不改点 / 视图对象，`lmkd=None` 时导出 `"[]\\n"` 或只有表头）；子网格 `subset()` 上只含子网格的点。
        实现委托模块级 `export_result_view`（见 `memcg_global_export.py` 与 knowledge/04 4.21）。
        """
        return export_result_view(self, kind, fmt=fmt, indent=indent)

    # ---------- 7.37：跨点网格的区间 / 多取值切片（subset 的推广） ----------
    def slice_grid(
        self,
        criteria: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> "MemcgGlobalWhatIfResult":
        """按「轴 → 切片条件」切出子网格（7.37，闭合 7.36 遗留「subset 只支持等值切片」）。

        条件写法（`criteria` 映射与关键字参数都可用，同名轴以关键字参数为准）：
        - 标量等值：`{"link.lmkd.min_adj": 850}`（与 `subset` 同语义）；
        - 多取值集合：`{"link.lmkd.min_adj": [800, 900]}`（`list / tuple / set / frozenset`，内部 OR，逐个须在轴取值序列里）；
        - `range`：`{"link.lmkd.kill_timeout_ms": range(0, 501, 500)}`（Python 半开区间，只匹配非 bool 数值）；
        - `AxisWindow`（`memcg_global_slice.AxisWindow`）：`AxisWindow(800, 850)` / `AxisWindow(lo=850)` /
          `AxisWindow(lo=800, hi=850, hi_inclusive=False)`（显式区间，`None` 表示该端不设界，只匹配非 bool 数值）。
        多轴之间是 AND。返回**新的** `MemcgGlobalWhatIfResult`：`axis_names` 原样保留；`axis_values` 收窄为该轴在子网格里
        实际出现过的取值（仍按原 `axis_values` 顺序）；`points` 保持原网格顺序并复用点对象；原结果不被修改；子网格上
        `find / values / marginal / pivot / pivot_n / pareto / score / rows / 详情 / 跨点视图 / export / subset /
        slice_grid` 全部照常可用。报错都是 `ValueError`（没有任何轴条件 `slice_grid 至少需要一个轴条件`、条件不是映射
        `切片条件必须是 轴名 → 取值 映射`、轴名无法解析 / 轴不属于本网格 `未知轴 ...`、标量 / 多取值越界
        `轴 ... 的取值 ... 不在本网格里（可选: [...]）`、空集合 `轴 ... 的多取值切片不能为空`、`range` / `AxisWindow` 无匹配
        `轴 ... 的 range|区间切片 ... 没有匹配任何取值（可选: [...]）`、不支持的切片条件 `切片条件 ... 不支持`、过滤后为空
        `按条件 {...} 过滤后没有任何点`）。实现委托模块级 `slice_points`（见 `memcg_global_slice.py` 与 knowledge/04 4.22）。
        """
        merged: Dict[str, Any] = {}
        if criteria is not None:
            if not isinstance(criteria, Mapping):
                raise ValueError("切片条件必须是 轴名 → 取值 映射")
            merged.update(criteria)
        merged.update(kwargs)
        kept, narrowed = slice_points(
            self.points,
            self.axis_names,
            self.axis_values,
            merged,
            canonicalize=canonical_global_axis_name,
        )
        return MemcgGlobalWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    # ---------- 7.41：跨点网格的派生指标过滤（slice_grid 的指标侧补充） ----------
    def filter_grid(
        self,
        where: Any = None,
        *,
        criteria: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> "MemcgGlobalWhatIfResult":
        """按派生指标（可叠加轴等值条件）过滤出子网格（7.41；7.43 支持 all / any / not 布尔组合与嵌套，闭合 7.42 报告 §6 遗留 1）。

        - `where`：派生指标条件，支持 `MetricWhere(metric, op, value)`（`memcg_global_filter.MetricWhere`，本模块
          亦导出 `MetricAll / MetricAny / MetricNot`）、三元组 `(metric, op, value)`、映射 `{"metric", "op", "value"}`、
          布尔映射 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` 或它们的任意可迭代序列（序列是隐式 AND、
          保序短路；7.43 起可任意嵌套，入口经 `normalize_filter`，嵌套层数上限 `FILTER_MAX_DEPTH = 32`）；指标名同
          `values()`（扁平化 summary 字段 / `first_under_min_step`），未知指标报
          `未知指标 '...'（可用扁平化 summary 字段、first_under_min_step）`；运算符 ∈
          `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`；
        - `criteria`（`轴名 → 取值` 等值映射）与关键字参数先走 `subset()` 收窄子网格（轴条件先于指标条件校验，
          报错沿用 `subset` 文案）；只给轴条件不给 `where`（或 `where` 为空序列）时等价于 `subset()`（返回该新
          对象）；两者都没给报 `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；
        - 返回**新的** `MemcgGlobalWhatIfResult`：`axis_names` 原样保留；`axis_values` 按保留点收窄为该轴实际出现
          过的取值（仍按原 `axis_values` 顺序）；`points` 保持原网格顺序并复用不可变点对象；原结果不被修改；
        - 过滤后没有任何点 → `ValueError`：`按指标条件 lmkd_kills >= 2 过滤后没有任何点（当前子网格共 2 个点）`
          （布尔组合经 `describe_filter` 格式化：`a 或 b`、`非(a)`、复合孩子加圆括号）；
          条件格式 / 运算符 / `bool` / `None` / 不可比较类型报错见 `memcg_global_filter`；
        - 子网格上 `find / values / marginal / pivot / blocked_reason_pivot / kills_by_pid / export / subset /
          slice_grid / filter_grid` 照常可用。实现委托 `memcg_global_filter`（见 knowledge/04 4.26 ~ 4.28）。
        """
        if criteria is not None or kwargs:
            base = self.subset(criteria, **kwargs)
        else:
            base = self
        expr = normalize_filter(where)
        if expr is None:
            if base is self:
                raise ValueError(
                    "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
                )
            return base
        kept = filter_by_metrics(base.points, expr, metric_getter=metric_value)
        if not kept:
            raise ValueError(
                f"按指标条件 {describe_filter(expr)} 过滤后没有任何点（当前子网格共 {len(base.points)} 个点）"
            )
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return MemcgGlobalWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    # ---------- 7.44：跨点网格按派生指标排序取前 N 名（filter_grid 的排序侧补充） ----------
    def top_grid(
        self, metric: Any, n: int, *, maximize: bool = False
    ) -> "MemcgGlobalWhatIfResult":
        """按单个数值指标排序取前 N 名的子网格（7.44，闭合 7.43 报告 §6 遗留「`filter_grid` 无排序 Top-N」）。

        - `metric`：指标名，口径同 `values()` / `best(metric)`（扁平化 summary 字段如 `lmkd_kills` /
          `under_min_steps` / `free_floor_kb` / `sys_psi_peak_some_avg10` / `global_donor_steps_total`，或派生指标
          `first_under_min_step`）；未知指标报 `未知指标 '...'（可用扁平化 summary 字段、first_under_min_step）`；
        - `n`：取前几名，必须是 `>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于点数时
          返回全部点的全排序（不报错）；
        - `maximize`：默认 `False` 越小越好（与 `best(minimize=True)` / `pareto` / `score` 同一默认方向），
          `True` 越大越好；非 bool 报 `maximize 必须是 bool，得到 ...`；`metric` 非空字符串校验同口径
          （`metric 必须是非空字符串，得到 ...`）；
        - 取值口径：某点为 `None`（如全程无缺口的 `first_under_min_step`）报
          `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与 `best` 逐字一致）；非数值报
          `指标 '...' 不是数值: ...`；`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`；
        - 稳定排序：取值并列时保持原网格顺序；返回**新的** `MemcgGlobalWhatIfResult`：`points` 按**排名顺序**（最优
          在前）复用原不可变点对象（跨点视图 / 透视 / 导出跟着按排名顺序只含这 N 个点）、`axis_names` 原样保留、
          `axis_values` 按保留点收窄（仍按原顺序、不删轴）；原结果不被修改；
        - 常与 `filter_grid` / `subset` / `slice_grid` 连用（先过滤再排序取头部）；子网格上 `find / values / best /
          marginal / pivot / pivot_n / pareto / score / rows / 详情 / 跨点视图 / blocked_reason_pivot /
          export_blocked_reason_pivot / subset / slice_grid / filter_grid / top_grid` 照常可用。实现委托
          `whatif_query.top_points`（见 knowledge/04 4.29 节）。
        7.65：`metric` 还可传排序键表达式节点（`memcg_global_filter` 的十类节点：`MetricBinary` / `MetricCall` / `MetricNeg` 与七类聚合节点
        `MetricAggregate` / `MetricQuantile` / `MetricWeighted` / `MetricGroupAggregate` / `MetricGroupQuantile` /
        `MetricGroupWeightedQuantile` / `MetricGroupWeighted`，可任意嵌套，如 `avg_by("link.lmkd.min_adj", "lmkd_blocked_steps") - "lmkd_kills"`）；
        表达式键在**整个候选点集** `self.points` 上求值（聚合 / 分组 / 嵌套聚合基准是全部点，分组轴读 `point.params[轴名]`），
        折成指标名的节点（`lmkd_kills + 0`）与直接传指标名同序、折成常量的节点（`lmkd_kills - lmkd_kills` → `0.0`）每点同值稳定保序；
        表达式键报错主语是归一后的指标名或表达式描述（`avg_by(g, kills)`、`(kills - avg_by(g, kills))`、`0.0`），旧指标名文案逐字不变。
        """
        ranked = top_points(
            self.points, metric, n, maximize=maximize, metric_value=metric_value
        )
        kept = tuple(point for point, _value in ranked)
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return MemcgGlobalWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    # ---------- 7.46：多指标字典序 Top-N 与按轴分组每组 Top-N（top_grid 的排序侧增强） ----------
    def top_grid_multi(
        self, metrics: Any, n: int, *, maximize: Any = ()
    ) -> "MemcgGlobalWhatIfResult":
        """按多个数值指标做字典序排序取前 N 名的子网格（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 单指标无多指标字典序」）。

        - `metrics`：非空指标名序列（字典序：先比第 1 个，相等再比下一个），每个指标口径同 `top_grid(metric, ...)`
          （`values()` / `best(metric)`：扁平化 summary 字段如 `lmkd_kills` / `under_min_steps` / `free_floor_kb` /
          `sys_psi_peak_some_avg10` / `global_donor_steps_total`，或派生指标 `first_under_min_step`；未知指标报
          `未知指标 '...'（可用扁平化 summary 字段、first_under_min_step）`）；传单个字符串报
          `metrics 必须是指标名序列（如 [...]），不能只传一个字符串 '...'`；空序列报 `metrics 不能为空`；某项不是非空
          字符串报 `metrics 里的每个指标名必须是非空字符串，得到 ...`；重复指标报 `metrics 不能有重复指标 '...'`；
        - `maximize`：指标名序列或单个指标名（默认 `()` = 全部越小越好；与 `pareto` / `score` 同一约定），列在其中的
          指标越大越好；非序列 / 含 bool 等报 `maximize 必须是指标名序列或单个指标名，得到 ...`，某项不是非空字符串
          报 `maximize 里的每个指标名必须是非空字符串，得到 ...`，含不在 `metrics` 里的指标报
          `maximize 含有不在 metrics 中的指标: '...'`；
        - `n`：`>= 1` 的整数（`bool` 不算），否则 `n 必须是 >= 1 的整数，得到 ...`；`n` 大于点数时返回全部点的全排序；
        - 校验顺序：`metrics` → `maximize` → `n` → `points` 不能为空；取值 `None` / `NaN` / 非数值 / 未知指标报错口径同 `top_grid`；
        - 并列稳定：整个指标向量完全并列时保持原网格顺序；返回**新的** `MemcgGlobalWhatIfResult`：`points` 按**排名顺序**
          复用原不可变点对象、`axis_names` 保留、`axis_values` 按保留点收窄（仍按原顺序、不删轴）；原结果不被修改；单指标且
          `maximize=()` 时与 `top_grid(metric, n, maximize=False)` 同序。实现委托 `whatif_query.top_points_multi`
          （见 knowledge/04 4.31 节）。
        7.65：`metrics` 每项还可为排序键表达式节点（与 `top_grid` 同一口径，整列在整个 `self.points` 上求值），`maximize` 每项同理
        且可直接传单个节点（如 `maximize=[avg_by("link.lmkd.min_adj", "lmkd_blocked_steps")]`）；节点先归一，折成指标名 / 常量的节点与
        同值字符串 / 常量同口径去重（`[lmkd_kills + 0, "lmkd_kills"]` 报重复）。
        """
        ranked = top_points_multi(
            self.points, metrics, n, maximize=maximize, metric_value=metric_value
        )
        kept = tuple(point for point, _values in ranked)
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return MemcgGlobalWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )

    def top_grid_by(
        self, group_by: Sequence[str], metric: Any, n: int, *, maximize: bool = False
    ) -> "MemcgGlobalWhatIfResult":
        """按轴分组、每组内按单个数值指标取前 N 名的子网格（7.46，闭合 7.45 报告 §6 遗留「`top_grid` 无分组 Top-N」）。

        - `group_by`：非空轴名序列（可一个轴如 `["link.lmkd.min_adj"]`，或多个轴；轴写法同 `parse_global_axis`，经
          `canonical_global_axis_name` 归一）；规则同 `pivot_n`：传单个字符串 / bytes / 映射 / 非可迭代报
          `group_by 必须是轴名序列（如 [...]），不能只传一个字符串 '...'` / `group_by 必须是轴名序列，得到 ...`，空序列
          `group_by 不能为空`，每个轴名必须是非空字符串（否则 `group_by 里的每个轴名必须是非空字符串，得到 ...`），未知轴
          `未知轴 '...'（本网格的轴: ...）` / `无法识别的轴名 ...`，归一后重复 `group_by 需要 N 个不同的轴（'...' 重复）`；
        - `metric` / `maximize` / `n` 口径同 `top_grid`（单指标、默认越小越好、`maximize` 必须是 bool、`n >= 1` 的 int）；
          校验顺序：`metric` → `maximize` → `n` → `group_by` → `points` 不能为空；
        - 分组与顺序：分组键 = 点在 `group_by` 各轴上的取值元组；各组按 `group_by` 轴顺序对 `axis_values` 做笛卡尔展开
          （第 1 个轴最外层）依次输出、没有点的组跳过；组内用 `rank_points` 稳定排序取前 `min(n, 组内点数)` 名（并列保持
          原顺序）；返回 `[(point, float(指标值)), ...]` 展平后的扁平顺序；
        - 返回**新的** `MemcgGlobalWhatIfResult`：`points` 按上述顺序复用原不可变点对象、`axis_names` 保留、`axis_values`
          按保留点收窄（仍按原顺序、不删轴）；原结果不被修改；子网格上既有查询 / 跨点视图 / 导出照常可用。实现委托
          `whatif_query.top_points_by_group`（见 knowledge/04 4.31 节）。
        7.65：`metric` 还可传排序键表达式节点；表达式里的聚合 / 分组 / 嵌套聚合在**每个组自己的点集**上求值（候选点集 = 该组内的点，
        组内只有 1 个点时分组聚合即该点自身取值），不是全网格口径。
        """
        ranked = top_points_by_group(
            self.points,
            metric,
            n,
            group_by,
            axis_names=self.axis_names,
            axis_values=self.axis_values,
            canonicalize=canonical_global_axis_name,
            maximize=maximize,
            metric_value=metric_value,
        )
        kept = tuple(point for point, _value in ranked)
        narrowed = narrow_axis_values(self.axis_names, self.axis_values, kept)
        return MemcgGlobalWhatIfResult(
            axis_names=self.axis_names, axis_values=narrowed, points=kept
        )


    # ---------- 7.38：跨点视图的阻断原因 × 参数轴透视（7.40 加 metric 多口径） ----------
    def blocked_reason_pivot(
        self, axes: Sequence[str], *, metric: str = "steps"
    ) -> Dict[str, Dict[Tuple[Any, ...], Union[int, float]]]:
        """把阻断原因计数按参数轴取值做成透视表（7.38，闭合 7.37 遗留「阻断原因按参数列透视表未做」；
        7.40 加 `metric` 口径：`steps` 阻断次数 / `points` 被挡点数 / `share` 列内占比）。

        - `axes`：非空轴名序列（`["link.lmkd.min_adj"]` / `["link.lmkd.min_adj", "link.lmkd.kill_timeout_ms"]`；
          传单个字符串会 `ValueError`，须写成列表）；轴名写法同 `parse_global_axis`（先经 `canonical_global_axis_name`
          归一），须属于本网格且归一后不重复；
        - `metric`（7.40，关键字，默认 `"steps"`）∈ `PIVOT_METRICS = ("steps", "points", "share")`；先校验口径再校验
          `axes`，非法口径报 `未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）`；
        - 返回 `原因 → {轴取值元组 → 单元格}`：外层原因键只含出现过的原因、按网格里首次出现的先后（与
          `blocked_reasons()` 的外层键序一致，三种口径键序相同）；内层列按 `axes` 给定顺序做笛卡尔展开（第 1 个轴
          最外层、每轴按 `axis_values` 顺序），每个原因对每一列都有一格（没有阻断的列补 0）；单元格口径：
          `"steps"` = 该原因在该列所有点的阻断次数合计（`int`，与 7.38 逐字段一致）；`"points"` = 该列里出现过该原因
          的网格点数（`int`）；`"share"` = 该原因在该列全部原因阻断次数里的占比（`float`，
          `round(steps / 列合计, 6)`，列合计 0 的列恒 `0.0`）；没有任何阻断 → `{}`；
        - 只读：原结果不变；每次调用都新建嵌套字典，改返回值不影响 `points` / 下一次调用；子网格
          `subset() / slice_grid()` 上列与阻断只含子网格的点；
        - 报错都是 `ValueError`：未知口径（`未知透视口径 ...`）、`axes` 是单个字符串 / 映射（`axes 必须是轴名序列
          （如 ['link.lmkd.min_adj']），不能只传一个字符串 ...`）、`axes` 为空（`blocked_reason_pivot 至少需要一个轴`）、
          轴名无法解析 / 轴不属于本网格（`未知轴 '...'（本网格的轴: ...）` 等）、归一后重复
          （`blocked_reason_pivot 需要 N 个不同的轴（'...' 重复）`）。
        实现委托模块级 `pivot_blocked_reasons`（见 `memcg_global_reason_pivot.py` 与 knowledge/04 4.23 / 4.25）。
        """
        return pivot_blocked_reasons(
            self.points,
            self.axis_names,
            self.axis_values,
            axes,
            canonicalize=canonical_global_axis_name,
            metric=metric,
        )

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

        - `axes`：非空轴名序列（同 `blocked_reason_pivot`；校验与报错文案完全沿用：单个字符串 / bytes / 映射 / 空序列 /
          未知轴 / 无法解析轴 / 归一后重复都是 `ValueError`）；表头与记录列名用归一后的规范轴名
          （`canonical_global_axis_name`，如 `["link.lmkd.min_adj", "link.lmkd.kill_timeout_ms"]`）；
        - `metric`（7.40，关键字，默认 `"steps"`）∈ `PIVOT_METRICS`：先经 `blocked_reason_pivot` 校验并取表（未知口径
          报 `未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）`）；`"steps"` / `"points"` 的 `count` 列是整数，
          `"share"` 的 `count` 列是 `float`（占比 0.0 ~ 1.0）——导出层对 `"share"` 走 `allow_float=True` 放行非负浮点，
          其余口径仍只收非负整数；
        - 摊平口径：记录列表按「原因序（透视表外层插入顺序）× 列序（内层插入顺序）」展开，每条记录
          `{"reason": 原因, <轴 1>: 取值, ..., "count": 计数}`（键序 = `("reason", *axes, "count")`；元组取值 → 列表）；
        - `fmt="json"`（默认）：记录数组文本（`ensure_ascii=False`、末尾 `\n`，空透视表 `"[]\n"`，`indent` 默认 2、
          `None` → 单行紧凑）；`fmt="csv"`：首行表头 `reason,<轴 1>,...,<轴 n>,count` + 每条记录一行（`\n` 换行、
          最少引号、`None → ""`、`bool → true|false`、tuple·list → `|` 连接，空透视表只剩表头；占比按 `str(float)`
          输出如 `0.666667` / `1.0` / `0.0`）；
        - 只读（不改点 / 结果对象）；子网格 `subset() / slice_grid()` 上只含子网格的列与阻断；`steps` 口径每原因各列
          合计 == `blocked_reasons()[原因]["steps"]`、`points` 口径 == `blocked_reasons()[原因]["points"]`；不改 5 视图
          `export(kind)`；
        - 报错：`fmt` 不是 `"json" / "csv"` → `未知导出格式 ...`；`indent` 非法 → `indent 必须是非负整数或 None，得到 ...`；
          `axes` / `metric` 相关 → 同 `blocked_reason_pivot`（先调 `blocked_reason_pivot` 校验并取表）。
        实现委托模块级 `export_pivot`（见 `memcg_global_export.py` 与 knowledge/04 4.24 / 4.25）。
        """
        if not isinstance(axes, (str, bytes, Mapping)):
            axes = list(axes)
        table = self.blocked_reason_pivot(axes, metric=metric)
        canon_axes = [canonical_global_axis_name(raw) for raw in axes]
        return export_pivot(
            canon_axes,
            table,
            fmt=fmt,
            indent=indent,
            allow_float=(metric == "share"),
        )


def run_memcg_global_grid(
    base_groups: Sequence[MemcgGroupConfig],
    members_factory: Callable[[], Iterable[MemcgMember]],
    steps: Iterable[Tuple[int, Sequence[MemcgCharge]]],
    axes: Mapping[str, Sequence[Any]],
    *,
    config: Optional[MemcgConfig] = None,
    link: Optional[GlobalLinkConfig] = None,
    free_kb: int = 0,
    max_points: int = DEFAULT_MAX_POINTS,
) -> MemcgGlobalWhatIfResult:
    """对 `axes` 的笛卡尔积逐点回放 `MemcgGlobalLink`，返回 `MemcgGlobalWhatIfResult`。

    - `base_groups`：基准组限额（每个点由 `apply_global_axes` 在其上替换，不被修改）；
    - `members_factory`：每个点调用一次，返回该次回放用的全新 `MemcgMember` 列表（成员账本会被仿真改写，
      不能跨点复用同一个对象）；
    - `steps`：`(ts_ms, charges)` 序列（与 `MemcgGlobalLink.run` 同序），先物化成 list 供每个点复用
      （`MemcgCharge` 是 frozen 的，可安全共享）；
    - `config`：基准 `MemcgConfig`（None = 默认配置）；`link`：基准 `GlobalLinkConfig`（None = 默认 min 0 / low 0，
      即不启用整机联动）；`free_kb`：初始宿主空闲（透传）；
    - `max_points`：点数上限（防止轴 / 取值过多把 CI 拖垮）。
    """
    if not axes:
        raise ValueError("axes 不能为空（至少给一个参数轴）")
    if max_points < 1:
        raise ValueError("max_points 必须 >= 1")
    base_link = link if link is not None else GlobalLinkConfig()
    base_names = [g.name for g in base_groups]
    canonical_axes: Dict[str, Tuple[str, str, str]] = {}
    axis_values: Dict[str, Tuple[Any, ...]] = {}
    for raw_name, raw_values in axes.items():
        canon = canonical_global_axis_name(raw_name)
        if canon in canonical_axes:
            raise ValueError(f"轴名归一后重复: {raw_name!r} 与已有轴都指向 {canon}")
        parsed = parse_global_axis(raw_name)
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
    points: List[MemcgGlobalWhatIfPoint] = []
    for combo in itertools.product(*(axis_values[n] for n in axis_names)):
        params = dict(zip(axis_names, combo))
        try:
            groups, lk = apply_global_axes(base_groups, base_link, params)
            link_obj = MemcgGlobalLink(
                groups, members_factory(), config=config, link=lk, free_kb=free_kb
            )
            link_obj.run(step_list)
        except ValueError as exc:
            raise ValueError(f"参数组合 {format_params(params)} 非法: {exc}") from exc
        raw_summary = link_obj.summary()
        flat = flatten_global_link_summary(raw_summary)
        flat["free_floor_kb"] = min(
            (r.free_kb for r in link_obj.history), default=link_obj.sim.free_kb
        )
        flat["under_min_peak_kb"] = max(
            (r.under_min_kb for r in link_obj.history), default=0
        )
        flat["protected_steps_total"] = sum(
            len(r.protected_groups) for r in link_obj.history
        )
        under_min_steps = tuple(
            idx + 1
            for idx, result in enumerate(link_obj.history)
            if result.under_min_kb > 0
        )
        # 7.32：点级 LMKD 击杀明细（非标量）直接取该点 summary() 的 pid 列表 / 原因原字典与逐步 kills 记录
        kill_records = tuple(
            kill for step_result in link_obj.history for kill in step_result.kills
        )
        points.append(
            MemcgGlobalWhatIfPoint(
                params=params,
                summary=flat,
                under_min_steps=under_min_steps,
                lmkd_killed_pids=tuple(raw_summary.get("lmkd_killed_pids") or ()),
                lmkd_blocked_reason_counts=dict(
                    raw_summary.get("lmkd_blocked_reason_counts") or {}
                ),
                lmkd_kill_records=kill_records,
            )
        )
    return MemcgGlobalWhatIfResult(
        axis_names=axis_names, axis_values=axis_values, points=tuple(points)
    )
