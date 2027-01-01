"""端到端内存回收链路仿真：水位触发 → 文件页回收 → zram 换出 → LMKD 杀进程（教学模型）。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md`（把 `knowledge/10` 的水位线、
`knowledge/03` 的 zram 压缩收益、`knowledge/02` 的 LMKD victim 选择串成一条时间线）。

本模块把仓库里已有的单点教学模型组合起来做"what-if 回放"：
- `watermark.reclaim_action` 判定当前空闲内存落在 OK / kswapd / direct_reclaim 哪一档；
- 需要回收时先回收 **cached / frozen 进程的文件页**（active 进程不回收，简化）；
- 文件页不够就把 cached / frozen 进程的**匿名页换出到 zram**：
  换出 x kB 原始匿名页，压缩后占用 `int(x / compress_ratio)` kB，空闲净增 `x - 压缩后占用`；
- 回收完仍低于 min 水位 → 走 LMKD 路径：用 `lmkd.select_victim`（按 oom_score_adj、
  同分看 rss、再按 pid）杀一个 `oom_score_adj >= reclaim_adj_threshold` 的进程，
  释放它的常驻 anon + file + 它占用的 zram 压缩空间；两次 kill 之间受 `kill_timeout_ms` 冷却约束。
- 可选 PSI 触发路径（`SimConfig.psi` 不为 None 时启用）：每步用 `psi_dynamics.PsiDynamics`
  按回收动作更新 some/full avg10，再用 `lmkd.decide_kill_level` 求压力等级；等级 >=
  `SimConfig.psi_kill_level` 时**即使空闲 >= min 也允许杀一个进程**（KillEvent.reason=
  `psi_critical`，每步最多一次），杀完后 PSI 按 relief_factor 折扣释放。
- 可选 PSI 反压回收（`SimConfig.psi_backpressure` 不为 None 且已启用 `psi` 时启用，见
  knowledge/12 第 7.4 节）：每步 `psi.observe(action)` 之后，若 some/full 任一达到
  `PsiBackpressureConfig.some_threshold / full_threshold`，且空闲仍低于
  `low_watermark_kb + target_margin_kb`，就**提前**按同一回收阶梯（文件页 → zram 换出）
  把空闲垫到目标水位——压力还没把空闲压到 low 以下就先回收，避免下一步落入 direct reclaim
  让 full 连续累积。反压只做回收，不杀进程、不改 `blocked_reason`。
  PSI 反压的**换出代价**可选建模（见 knowledge/12 第 7.9 节）：`PsiBackpressureConfig` 的
  `swap_cost_some_per_mb` 把本步反压换出的原始匿名页量折算成 some avg10 额外增量（经
  `PsiDynamics.add_some` 叠加并刷新峰值），`compress_ms_per_mb` 折算成 zram 压缩 CPU 耗时
  （`StepResult.backpressure_compress_ms`，累计进 `summary()`）；两系数默认 0.0 = 不计代价。
  换出代价可推广到**全部换出**（见 knowledge/12 第 7.10 节）：`SimConfig.swap_cost`
  （`swap_cost.SwapCostConfig`，要求同时启用 `psi`）优先于旧的反压系数——`scope="all"` 时
  常规水位回收（kswapd / direct 的 `_swap_out`）与反压换出一起计代价，`scope="backpressure"`
  等价旧口径；本步合计压缩耗时记 `StepResult.swap_compress_ms` / `summary()["swap_compress_ms"]`，
  本步叠加到 some 的代价增量记 `StepResult.swap_cost_some` / `summary()["swap_cost_some"]`；
  `backpressure_compress_ms` 仍只统计反压换出那部分。
- 可选 LMKD 策略模式（`SimConfig.lmkd` 不为 None 时启用，见 knowledge/12 第 7.3 节）：把杀进程
  决策从"水位 + kill_timeout + reclaim_adj_threshold"换成 `lmkd_policy.LmkdStrategy.decide()`：
  每步构造 `MemorySample`（PSI avg10 来自 `self.psi`；swap 余量来自 `swap_total_kb` 与存活
  进程累计 `swapped_kb`；`pgscan/pgsteal` 由仿真按回收动作累计），候选取全部存活进程的
  oom_score_adj（阈值由 `LmkdConfig` 的 `medium_adj/critical_adj` 按等级决定），**一次 poll
  最多杀一个进程**（`KillEvent.reason="lmkd_<level>"`），杀后 `psi.relieve()`。
  运行时内存输入（见 knowledge/12 第 7.5 节）：
  - `MemorySample.mem_total_kb = SimConfig.mem_total_kb`；
  - `MemorySample.mem_available_kb = min(mem_total_kb, free_kb + Σ cached/frozen 存活进程剩余 file_kb)`
    （教学近似 MemAvailable：空闲 + 可立即回收的文件页，不含 active 进程文件页、不含可换出匿名页）；
    供 `use_minfree_levels` 比例定级与 `lowmem_min_oom_score` 内存极低兜底使用；
  - `MemorySample.direct_reclaim_ms` = 连续 direct_reclaim 步的累计卡顿时长：每步 action 为
    direct_reclaim 时加 `SimConfig.direct_reclaim_step_ms`（默认 0.0 = 不模拟），任一非 direct 步清零；
    供 `direct_reclaim_threshold_ms` 判定“卡死”使用。
- 可选 workingset refault（`SimConfig.refault` 不为 None 时启用，见 knowledge/12 第 7.6 节）：
  `_reclaim_file` 回收掉的文件页记入进程的 `evicted_kb`（可被回读的工作集）；每步 alloc 之后、
  水位判定之前，从 cached/frozen 存活进程的 `evicted_kb` 里按 oom_score_adj 降序、pid 升序把最多
  `SimConfig.refault_kb_per_step` kB 回读为常驻文件页（`file_kb += x`、消耗空闲内存，触底钳制为 0）；
  回读 kB 按 `RefaultConfig.page_kb` 折成页数累计为 `workingset_refault_pages`；每步用
  `refault.WorkingsetThrashTracker.observe()`（lmkd.cpp 窗口口径）算 `refault_thrashing`（整数百分比），
  击杀进程后 `reset_after_kill()` 重设窗口基线。默认（`lmkd_thrashing_source="pgscan"`）下该统计只做诊断，
  `LmkdStrategy` 仍用 `pgscan/pgsteal` 口径；把 `SimConfig.lmkd_thrashing_source` 设为 `"refault"`（需要同时
  设置 `lmkd` 与 `refault`）后，`WorkingsetThrashTracker` 回接为 `LmkdStrategy` 的 thrashing 门槛输入：
  策略与诊断共享同一个 tracker（每步只在 `LmkdStrategy.decide` 里 observe 一次），`MemorySample` 传入
  `workingset_refault_pages / file_cache_pages`，`pgscan/pgsteal` 不参与 thrashing，kill 由策略内部的
  `reset_after_kill` 重设窗口（见 knowledge/12 第 7.7 节）。
- 可选 zram swap-in 缺页（`SimConfig.swap_in` 不为 None 且 `fault_kb_per_step > 0` 时启用，见
  knowledge/12 第 7.13 节）：每步 alloc（与 workingset refault）之后、水位判定之前，从 cached/frozen
  存活进程**仍在 zram 里**的匿名页（`swapped_kb` / `zram_kb`）按 oom_score_adj 降序、pid 升序换入最多
  `fault_kb_per_step` kB 原始页：`anon_kb += x`、`zram_kb -= c`（`c = int(x / ratio)`，取完该进程全部
  换出页时 `c = zram_kb`）、`swapped_kb -= x`、`zram_used_kb -= c`、`free_kb = max(0, free_kb − (x − c))`
  ——净效应与换出相反；换入 kB 按 `SwapInConfig.page_kb` 折成页数累计为 `swap_in_pages`（pswpin 口径），
  按 `decompress_ms_per_mb` 折算解压耗时 `swap_in_ms`，按 `cost_some_per_mb` 经 `PsiDynamics.add_some`
  叠加 some 增量 `swap_in_cost_some`（叠加时点在 `psi.observe` 与换出代价之后、策略 `decide` 之前，
  因此不改本步反压判定、但会进入本步的 `psi_level` 与策略输入）。换入让空闲下降，可能本步就再次触发
  回收把同一批页换出去（换入-换出抖动）。
- 可选按访问热度的换入率（`SimConfig.swap_in_heat` 不为 None 时启用，见 knowledge/12 第 7.17 节）：
  把 7.13 的「固定预算 + adj 序」换成**事件驱动**的每进程换入率——`step(..., accesses=[(pid, kb), ...])`
  给出本步被访问的已换出页 kB（同一 pid 多条累加，负值报错），每步 alloc 之后、换入之前为每个存活进程
  推进热度 `heat = min(1.0, round(decay × prev_heat + min(1.0, accessed_kb / swapped_kb), 6))`
  （无访问只衰减，首次全量访问一步满热），再对每个有访问的 cached/frozen 进程按
  `min(orig_backed, accessed_kb, floor(orig_backed × fault_rate × heat))` 换入（`orig_backed` 与账本回退
  同 `_swap_in`）；热度模式下 `SwapInConfig.fault_kb_per_step` 被忽略，`swap_in` 仍必须设置（页大小、
  解压耗时与 some 代价系数来自 `SwapInConfig`）；`heat_by_pid` / `heat_peak` 记录每进程热度与峰值（kill 清掉被杀进程），
  `summary()` 另出 `swap_in_heat_mode / swap_in_heat_peak`。
- 可选 zram 非线性压缩 / 解压耗时与按代价选换出对象（`SimConfig.zram_compress` 不为 None 时启用，见
  knowledge/12 第 7.19 节）：`zram_compress.ZramCompressConfig`（`compress_ms_per_mb` /
  `incompressible_ms_per_mb` / `decompress_ms_per_mb` / `copy_ms_per_mb` / `order="adj"|"cost"`）+
  每进程可压缩页比例 `SimProcess.compressibility` c ∈ (0, 1]（默认 1.0；c != 1.0 但未设 `zram_compress`
  在构造时报错）。设置后：`_swap_out` / `_apply_swap_in` / `_swap_in` / `_swap_in_by_heat` 改用进程自己的
  等效压缩比 `r_eff = R / (R − c·(R − 1))`（c = 1 时等于全局 `compress_ratio`，向后兼容）；换出压缩耗时
  （可压缩部分 `compress_ms_per_mb` + 不可压缩部分尝试压缩 `incompressible_ms_per_mb`）记
  `StepResult.zram_compress_ms`（含反压换出），换入解压 + 拷贝耗时记 `StepResult.zram_decompress_ms`，
  `summary()` 另出同名合计键；`order="cost"` 时换出候选按每净释放 kB 的压缩代价升序重排（同价
  `(-adj, pid)`），`order="adj"` 保持旧顺序。`swap_cost` / `swap_in` 的线性耗时口径不变（分开记账）。
  压缩 CPU 对 PSI 的反馈（见 knowledge/12 第 7.21 节）：`ZramCompressConfig.some_per_compress_ms > 0`
  时，本步 `zram_compress_ms`（常规 + 反压换出的非线性压缩耗时合计）经 `zram_compress.cost_some`
  折成 some avg10 增量 `round(zram_compress_ms × 系数, 3)`，在换出代价 / 换入代价之后、策略 decide
  之前用 `PsiDynamics.add_some` 叠加，记 `StepResult.zram_compress_cost_some` 与
  `summary()["zram_compress_cost_some"]`；系数 0（默认）不调用 `add_some`，与旧版逐字段一致。

模型假设（与现实的差距见 knowledge/12 第 8 节）：
- 只模拟"内存分配导致空闲下降"这一条主线，不模拟释放、kswapd 异步延迟；zram 换入已由 `SimConfig.swap_in`
  建模（解压耗时 + some 反馈 + 账本回退见 knowledge/12 第 7.13 节），但不模拟 zram 写回与 swap 文件；
- 空闲内存钳制在 0：分配超过当前空闲时记 free=0，缺口靠随后的回收/kill 补（杀不掉时用
  blocked_reason 标记，真实系统此时是持续 direct reclaim 甚至内核 OOM）；
- 文件页回收只针对 cached/frozen，不区分 page cache / 匿名页 LRU 细节；
- 默认（`psi=None`）只按水位杀进程；启用 `psi` 后杀进程条件为"回收后仍 < min 或 PSI 等级
  >= psi_kill_level"，PSI 动态本身是教学近似（真实内核按 10s/60s/300s 窗口衰减）；
- 设置 `lmkd`（`LmkdConfig`）后进入策略模式：杀进程只由 `LmkdStrategy.decide` 决定（等级滞回 /
  thrashing / swap 余量 / kill_timeout / 按等级 adj 阈值），一次 poll（= 一步）最多杀一个进程；
  PSI 等级输入来自 `psi`（不开 `psi` 时压力恒为 0 → `no_pressure`），不再用
  `decide_kill_level` 的空闲比例口径，也不再读 `reclaim_adj_threshold`；vmstat 的
  `pgscan/pgsteal` 是按回收动作构造的教学近似（direct 步 scan = steal + alloc_kb）；
- 策略模式的 MemAvailable 只算 free + cached/frozen 剩余文件页，未计可换出匿名页与 active
  文件页；`direct_reclaim_ms` 是 `direct_reclaim_step_ms × 连续 direct 步数` 的近似，不是内核计时；
  `lowmem` 兜底不看等级（无 PSI 时等级 NONE 也会杀），`KillEvent.reason` 仍沿用 `lmkd_<level>`；
- 所有默认值（水位、zram 上限、压缩比、冷却时间、PSI 增益/衰减）都是教学默认值，不是任何真机标定值。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

from .freezer_model import CACHED, FROZEN
from .lmkd import (
    CRITICAL,
    LEVEL_NAMES,
    LOW,
    MEDIUM,
    NONE,
    decide_kill_level,
    select_victim,
)
from .lmkd_policy import (
    LmkdConfig,
    LmkdReclaimDecision,
    LmkdStrategy,
    MemorySample,
)
from .refault import (
    RefaultConfig,
    WorkingsetThrashTracker,
    kb_to_pages,
    validate_refault_config,
)
from .psi_dynamics import (
    PsiBackpressure,
    PsiBackpressureConfig,
    PsiDynamics,
    PsiDynamicsConfig,
    validate_backpressure_config,
)
from .swap_cost import (
    SCOPE_BACKPRESSURE,
    SwapCostConfig,
    SwapCostModel,
    validate_swap_cost_config,
)
from .swapin import (
    SwapInConfig,
    SwapInModel,
    validate_swap_in_config,
)
from .swapin_heat import (
    SwapInHeatConfig,
    SwapInHeatModel,
    validate_swap_in_heat_config,
)
from .watermark import DIRECT_RECLAIM, KSWAPD, OK, reclaim_action
from .zram_compress import (
    ORDER_COST,
    ZramCompressConfig,
    ZramCompressModel,
    validate_compressibility,
    validate_zram_compress_config,
)

# 本模型里可被回收（文件页 / 换出匿名页 / 被杀）的进程状态
RECLAIMABLE_STATES = (CACHED, FROZEN)


def _resolve_swap_cost(config: "SimConfig") -> SwapCostModel | None:
    """有效换出代价模型：`SimConfig.swap_cost` 优先；否则回退到旧的反压换出系数（scope=backpressure）。"""
    if config.swap_cost is not None:
        return SwapCostModel(config.swap_cost)
    bp = config.psi_backpressure
    if bp is not None and (bp.swap_cost_some_per_mb > 0.0 or bp.compress_ms_per_mb > 0.0):
        return SwapCostModel(
            SwapCostConfig(
                swap_cost_some_per_mb=bp.swap_cost_some_per_mb,
                compress_ms_per_mb=bp.compress_ms_per_mb,
                scope=SCOPE_BACKPRESSURE,
            )
        )
    return None


@dataclass(frozen=True)
class SimConfig:
    """仿真配置（教学默认值：8 GB 总内存、low 300 MB / min 200 MB 水位）。

    - mem_total_kb：物理内存总量；
    - low_watermark_kb / min_watermark_kb：与 `watermark.py` 同口径的空闲水位；
    - zram_limit_kb：zram 压缩后可占用的物理内存上限；
    - compress_ratio：压缩比 = 原始匿名页 kB / 压缩后 kB，必须 > 1；
    - kill_timeout_ms：两次 kill 的最小间隔（LMKD 防连杀冷却）；
    - reclaim_adj_threshold：`oom_score_adj >=` 该值才算缓存类进程、才可被杀；
    - kill_heaviest：同 adj 时是否优先杀 rss 最大的（透传给 `lmkd.select_victim`）；
    - psi：PSI 动态模型配置；None（默认）= 只按水位杀进程，给一个 `PsiDynamicsConfig`
      即启用 PSI 触发路径；
    - psi_kill_level：PSI 压力等级达到该值就允许杀一个进程（LOW/MEDIUM/CRITICAL，
      默认 CRITICAL；注意 `decide_kill_level` 同时看空闲比例与 some/full）。
    - lmkd：`LmkdConfig`；设置后启用 LMKD 策略模式（`LmkdStrategy.decide` 驱动杀进程，
      每步最多 kill 一个，`reclaim_adj_threshold` 被忽略、由 `medium_adj/critical_adj`
      按等级控制阈值）。策略模式的压力等级输入来自 `psi`（未开 `psi` 时 PSI 恒为 0，
      等级永远 NONE → `blocked_reason="no_pressure"`），与 `decide_kill_level` 无关；
    - swap_total_kb：设备 swap 总量（kB，0 = 无 swap）；`swap_free_kb` 由
      `swap_total_kb - Σ存活进程 swapped_kb` 计算，只用于策略模式的 swap 余量门槛；
    - psi_backpressure：`PsiBackpressureConfig`；设置后启用 **PSI 反压回收**（要求同时启用
      `psi`，否则构造时报 ValueError）：每步 observe 后 some/full 达到阈值即提前把空闲垫高到
      `low_watermark_kb + target_margin_kb`；反压换出的原始匿名页可按 `swap_cost_some_per_mb`
      / `compress_ms_per_mb` 计入代价（默认 0.0 = 不计代价）；None（默认）= 不启用，行为与旧版完全一致；
    - direct_reclaim_step_ms：策略模式下每个连续 direct_reclaim 步计入
      `MemorySample.direct_reclaim_ms` 的毫秒数（0.0 = 不模拟 direct reclaim 卡顿时长，
      `direct_reclaim_stuck` 恒 False；> 0 时连续 direct 步累加、任一非 direct 步清零）；
    - refault：`RefaultConfig`（页大小 + lmkd thrashing 窗口）；设置后启用 workingset refault
      统计（`WorkingsetThrashTracker`），None（默认）= 不统计、与旧版完全一致；
    - refault_kb_per_step：每步 alloc 之后、水位判定之前，从 cached/frozen 存活进程的已回收
      文件页（`evicted_kb`）里回读的 kB 上限（默认 0 = 不回读；> 0 需要同时设置 `refault`）；
    - lmkd_thrashing_source：策略模式 thrashing 口径，`"pgscan"`（默认，`pgscan/pgsteal` 增量比）
      或 `"refault"`（lmkd.cpp workingset refault 窗口口径，需要同时设置 `lmkd` 与 `refault`；
      策略与诊断共享同一个 `WorkingsetThrashTracker`，kill 后由策略重设窗口）。
    - swap_cost：`swap_cost.SwapCostConfig`（换出代价模型的 scope 与两系数）；设置后启用
      **全部换出计代价**（要求同时启用 `psi`，否则构造时报 ValueError）：`scope="all"`（默认）
      时常规水位换出（kswapd / direct）与反压换出都按系数折算压缩耗时（`swap_compress_ms`）与
      some 增量（`swap_cost_some`，经 `PsiDynamics.add_some` 叠加）；`scope="backpressure"`
      等价第 7.9 节的旧口径（只看 `PsiBackpressureConfig` 两系数）。设置 `swap_cost` 后旧的两系数
      不再生效（统一由 `swap_cost` 决定）；None（默认）= 回退到旧反压系数 / 不计代价。
    - swap_in：`swapin.SwapInConfig`（zram 换入缺页：`page_kb` / `fault_kb_per_step` /
      `decompress_ms_per_mb` / `cost_some_per_mb`）；设置后每步 alloc（与 workingset refault）之后、水位
      判定之前，从 cached/frozen 存活进程仍在 zram 里的匿名页换入最多 `fault_kb_per_step` kB 原始页（见
      knowledge/12 第 7.13 节）：压缩块释放、`swap_kb` 回退、`free_kb` 净减 `x − int(x / ratio)`；解压耗时
      记 `swap_in_ms`、页数记 `swap_in_pages`（pswpin 口径）、`cost_some_per_mb > 0` 时经 `add_some` 叠加
      some 增量 `swap_in_cost_some`（**要求同时启用 `psi`**，否则构造时报 ValueError）。None（默认）=
      不换入、与旧版完全一致。
    - swap_in_heat：`swapin_heat.SwapInHeatConfig`（`decay` / `fault_rate`）；设置后启用**按访问热度的
      事件驱动换入率**（见 knowledge/12 第 7.17 节，要求同时设置 `swap_in`，否则构造时报 ValueError）：
      每步 `step(..., accesses=[(pid, kb), ...])` 给出被访问的已换出页 kB，先按
      `heat = min(1.0, decay × prev_heat + min(1.0, accessed_kb / swapped_kb))` 推进各进程热度（无访问只衰减），
      再对每个有访问的 cached/frozen 进程换入 `min(orig_backed, accessed_kb, floor(orig_backed × fault_rate × heat))`
      kB；热度模式下 `swap_in.fault_kb_per_step` 被忽略（事件驱动换入率替代全局固定预算）。
      None（默认）= 不走热度模式，行为与旧版完全一致。
    - zram_compress：`zram_compress.ZramCompressConfig`（`compress_ms_per_mb / incompressible_ms_per_mb /
      decompress_ms_per_mb / copy_ms_per_mb / order / some_per_compress_ms`）；设置后启用**非线性压缩 / 解压耗时**（按
      `SimProcess.compressibility` 区分可压缩与不可压缩页，等效压缩比 `r_eff = R / (R − c·(R − 1))`，
      压缩耗时记 `zram_compress_ms`、换入解压 + 拷贝耗时记 `zram_decompress_ms`）与**按代价选换出对象**
      （`order="cost"` 按每净释放 kB 的压缩代价升序排换出候选），见 knowledge/12 第 7.19 节。
      None（默认）= 全局 `compress_ratio` + adj 排序 + 不计非线性耗时，行为与旧版完全一致。
      `some_per_compress_ms > 0` 时再把本步 `zram_compress_ms`（含反压换出）折成 some avg10 增量
      （`zram_compress.cost_some`）经 `PsiDynamics.add_some` 叠加并记入 `StepResult.zram_compress_cost_some`
      / `summary()["zram_compress_cost_some"]`，见 knowledge/12 第 7.21 节（> 0 时要求同时启用 `psi`，
      否则构造时报 ValueError；默认 0.0 = 不反馈，与旧版逐字段一致）。
    """

    mem_total_kb: int = 8 * 1024 * 1024
    low_watermark_kb: int = 300_000
    min_watermark_kb: int = 200_000
    zram_limit_kb: int = 2 * 1024 * 1024
    compress_ratio: float = 2.0
    kill_timeout_ms: int = 1_000
    reclaim_adj_threshold: int = 900
    kill_heaviest: bool = True
    psi: PsiDynamicsConfig | None = None
    psi_kill_level: int = CRITICAL
    lmkd: LmkdConfig | None = None
    swap_total_kb: int = 0
    psi_backpressure: PsiBackpressureConfig | None = None
    direct_reclaim_step_ms: float = 0.0
    refault: RefaultConfig | None = None
    refault_kb_per_step: int = 0
    lmkd_thrashing_source: str = "pgscan"
    swap_cost: SwapCostConfig | None = None
    swap_in: SwapInConfig | None = None
    swap_in_heat: SwapInHeatConfig | None = None
    zram_compress: ZramCompressConfig | None = None


@dataclass
class SimProcess:
    """被仿真进程的内存账本（状态常量复用 `freezer_model` 的 active/cached/frozen）。"""

    name: str
    pid: int
    oom_score_adj: int
    anon_kb: int
    file_kb: int = 0
    state: str = CACHED
    killed: bool = False
    swapped_kb: int = 0  # 当前仍在 zram 中的原始匿名页 kB（换出累加、换入回退、被杀清零）
    zram_kb: int = 0     # 当前在 zram 中占用的压缩后 kB（换入释放、被杀清零）
    evicted_kb: int = 0  # 已被回收（丢弃）的 cached/frozen 文件页 kB，可被 workingset refault 回读
    # 7.19：该进程匿名页里可压缩页的比例 c ∈ (0, 1]（默认 1.0 = 全部可压缩，与全局 compress_ratio 同口径）。
    # 只有 SimConfig.zram_compress 非 None 时才会改变账本（有效压缩比 / 压缩耗时 / 按代价排序）；
    # c != 1.0 但未设置 zram_compress 会在 MemorySimulator 构造时报错。
    compressibility: float = 1.0


@dataclass(frozen=True)
class KillEvent:
    """一次 LMKD 风格 kill 的记录。"""

    ts_ms: int
    pid: int
    name: str
    oom_score_adj: int
    freed_kb: int
    reason: str


@dataclass(frozen=True)
class StepResult:
    """一次 `step()` 的结果快照。"""

    ts_ms: int
    alloc_kb: int
    action: str  # watermark.reclaim_action 的返回值：ok / kswapd / direct_reclaim
    reclaimed_file_kb: int
    swapped_kb: int
    zram_used_kb: int
    free_kb: int
    kills: tuple[KillEvent, ...]
    blocked_reason: str | None  # 仍低于 min 但未能继续 kill 时的原因：kill_timeout / no_victim
    psi_some_avg10: float = 0.0  # 本步结束时的 some avg10（PSI 未启用时恒为 0.0）
    psi_full_avg10: float = 0.0  # 本步结束时的 full avg10（PSI 未启用时恒为 0.0）
    psi_level: str = "none"  # 本步压力等级名：老路径用 decide_kill_level，策略模式用 LmkdStrategy.level
    psi_triggered: bool = False  # 本步 PSI 等级是否 >= psi_kill_level
    backpressure: bool = False  # 本步是否触发 PSI 反压提前回收（some/full 达阈值且免费 < 目标水位）
    backpressure_file_kb: int = 0  # 反压额外回收的 cached/frozen 文件页 kB
    backpressure_swapped_kb: int = 0  # 反压额外换出的原始匿名页 kB
    backpressure_compress_ms: float = 0.0  # 反压换出量的 zram 压缩 CPU 耗时（按 compress_ms_per_mb，默认 0.0）
    mem_available_kb: int = 0  # 策略模式传给 decide 的 MemAvailable 近似（非策略模式恒为 0）
    direct_reclaim_ms: float = 0.0  # 本步结束时连续 direct_reclaim 卡顿时长累计（按 direct_reclaim_step_ms）
    lowmem: bool = False  # 策略模式本轮是否命中 lowmem 兜底（非策略模式恒 False）
    direct_reclaim_stuck: bool = False  # 策略模式本轮是否判定卡在 direct reclaim（非策略模式恒 False）
    refault_kb: int = 0  # 本步 workingset refault 回读的已回收文件页 kB（未启用 refault 恒 0）
    workingset_refault_pages: int = 0  # 累计 workingset_refault 页数（vmstat 口径）
    refault_thrashing: int = 0  # 本轮 lmkd 窗口口径 thrashing 百分比（未启用 refault 恒 0）
    lmkd_thrashing_pct: float = 0.0  # 策略模式本轮判定用的 thrashing%（pgscan 或 refault，非策略模式恒 0.0）
    lmkd_thrashing: bool = False  # 策略模式本轮是否判定 thrashing（非策略模式恒 False）
    swap_compress_ms: float = 0.0  # 本步按有效换出代价模型计入的压缩 CPU 耗时（scope=all 含常规换出；未启用恒 0.0）
    swap_cost_some: float = 0.0  # 本步按有效换出代价模型经 add_some 叠加到 some 的增量（未启用/系数 0 恒 0.0）
    swap_in_kb: int = 0  # 本步从 zram 换入的原始匿名页 kB（未启用 swap_in / 无可换入页恒 0）
    swap_in_pages: int = 0  # 累计换入页数（/proc/vmstat pswpin 口径，按 SwapInConfig.page_kb 向上取整）
    swap_in_ms: float = 0.0  # 本步换入页的 zram 解压 CPU 耗时（按 decompress_ms_per_mb，默认 0.0）
    swap_in_cost_some: float = 0.0  # 本步因换入解压经 add_some 叠加到 some 的增量（按 cost_some_per_mb）
    zram_compress_ms: float = 0.0  # 7.19：本步换出（含反压换出）的非线性压缩耗时 ms（round 3；未设 zram_compress 恒 0.0）
    zram_decompress_ms: float = 0.0  # 7.19：本步换入（固定预算或热度事件）的解压 + 拷贝耗时 ms（round 3；未设 zram_compress 恒 0.0）
    zram_compress_cost_some: float = 0.0  # 7.21：本步非线性压缩耗时经 add_some 叠加到 some 的增量（some_per_compress_ms 折算；系数 0 / 未设 zram_compress / 无 psi 恒 0.0）


def _validate_config(config: SimConfig) -> None:
    if config.mem_total_kb <= 0:
        raise ValueError("mem_total_kb 必须 > 0")
    if config.min_watermark_kb < 0:
        raise ValueError("min_watermark_kb 不能为负")
    if config.low_watermark_kb < config.min_watermark_kb:
        raise ValueError("low_watermark_kb 不能小于 min_watermark_kb")
    if config.zram_limit_kb < 0:
        raise ValueError("zram_limit_kb 不能为负")
    if config.compress_ratio <= 1.0:
        raise ValueError("compress_ratio 必须 > 1（否则换出不能净释放内存）")
    if config.kill_timeout_ms < 0:
        raise ValueError("kill_timeout_ms 不能为负")
    if config.reclaim_adj_threshold < 0:
        raise ValueError("reclaim_adj_threshold 不能为负")
    if config.psi_kill_level not in (LOW, MEDIUM, CRITICAL):
        raise ValueError("psi_kill_level 必须是 LOW / MEDIUM / CRITICAL 之一")
    if config.swap_total_kb < 0:
        raise ValueError("swap_total_kb 不能为负")
    if config.direct_reclaim_step_ms < 0:
        raise ValueError("direct_reclaim_step_ms 不能为负")
    if config.refault_kb_per_step < 0:
        raise ValueError("refault_kb_per_step 不能为负")
    if config.refault is not None:
        validate_refault_config(config.refault)
    if config.refault_kb_per_step > 0 and config.refault is None:
        raise ValueError(
            "refault_kb_per_step > 0 需要同时设置 SimConfig.refault（页大小与统计窗口来自 RefaultConfig）"
        )
    if config.lmkd_thrashing_source not in ("pgscan", "refault"):
        raise ValueError("lmkd_thrashing_source 必须是 'pgscan' 或 'refault' 之一")
    if config.lmkd_thrashing_source == "refault":
        if config.lmkd is None:
            raise ValueError("lmkd_thrashing_source='refault' 需要同时设置 SimConfig.lmkd（thrashing 是策略模式门槛）")
        if config.refault is None:
            raise ValueError("lmkd_thrashing_source='refault' 需要同时设置 SimConfig.refault（窗口与页大小配置）")
    if config.psi_backpressure is not None:
        if config.psi is None:
            raise ValueError("psi_backpressure 需要同时启用 psi（some/full 输入来自 PsiDynamics）")
        validate_backpressure_config(config.psi_backpressure)
    if config.swap_cost is not None:
        if config.psi is None:
            raise ValueError(
                "swap_cost 需要同时启用 psi（换出代价的 some 增量经 PsiDynamics.add_some 叠加）"
            )
        validate_swap_cost_config(config.swap_cost)
    if config.swap_in is not None:
        validate_swap_in_config(config.swap_in)
        if config.swap_in.cost_some_per_mb > 0.0 and config.psi is None:
            raise ValueError(
                "swap_in.cost_some_per_mb > 0 需要同时启用 psi（换入代价的 some 增量经 PsiDynamics.add_some 叠加）"
            )
    if config.swap_in_heat is not None:
        if config.swap_in is None:
            raise ValueError(
                "swap_in_heat 需要同时设置 SimConfig.swap_in（页大小、解压耗时与代价系数来自 SwapInConfig）"
            )
        validate_swap_in_heat_config(config.swap_in_heat)
    if config.zram_compress is not None:
        validate_zram_compress_config(config.zram_compress)
        # 7.21：非线性压缩 CPU 代价反馈成 some 增量需要 PsiDynamics.add_some
        if config.zram_compress.some_per_compress_ms > 0.0 and config.psi is None:
            raise ValueError(
                "zram_compress.some_per_compress_ms > 0 需要同时启用 psi（压缩代价的 some 增量经 PsiDynamics.add_some 叠加）"
            )


class MemorySimulator:
    """按"分配 → 水位判定 → 回收阶梯"推进的确定性内存仿真器。"""

    def __init__(
        self,
        config: SimConfig | None = None,
        processes: Iterable[SimProcess] = (),
        *,
        free_kb: int | None = None,
    ) -> None:
        self.config = config or SimConfig()
        _validate_config(self.config)
        self.psi: PsiDynamics | None = (
            PsiDynamics(self.config.psi) if self.config.psi is not None else None
        )
        self.refault_tracker: WorkingsetThrashTracker | None = (
            WorkingsetThrashTracker(self.config.refault)
            if self.config.refault is not None
            else None
        )
        # 策略模式是否使用 refault 窗口口径的 thrashing（此时 tracker 由策略持有并共享）
        self._strategy_uses_refault = (
            self.config.lmkd is not None
            and self.config.lmkd_thrashing_source == "refault"
        )
        if self.config.lmkd is not None:
            self.strategy: LmkdStrategy | None = LmkdStrategy(
                self.config.lmkd,
                thrashing_source=self.config.lmkd_thrashing_source,
                tracker=self.refault_tracker if self._strategy_uses_refault else None,
            )
        else:
            self.strategy = None
        self.backpressure: PsiBackpressure | None = (
            PsiBackpressure(self.config.psi_backpressure)
            if self.config.psi_backpressure is not None
            else None
        )
        # 有效换出代价模型：SimConfig.swap_cost 优先，否则回退旧的反压系数（scope=backpressure）
        self.swap_cost: SwapCostModel | None = _resolve_swap_cost(self.config)
        self.swap_in: SwapInModel | None = (
            SwapInModel(self.config.swap_in) if self.config.swap_in is not None else None
        )
        # 按访问热度的换入率模型（7.17）：事件驱动，每进程热度存 heat_by_pid、峰值存 heat_peak
        self.swap_in_heat: SwapInHeatModel | None = (
            SwapInHeatModel(self.config.swap_in_heat)
            if self.config.swap_in_heat is not None
            else None
        )
        self.heat_by_pid: dict[int, float] = {}
        self.heat_peak = 0.0
        self.workingset_refault_pages = 0
        self.swap_in_pages = 0
        # 7.19：非线性压缩 / 解压耗时与按代价排序模型（SimConfig.zram_compress 为 None 时不启用）
        self.zram_compress: ZramCompressModel | None = (
            ZramCompressModel(self.config.zram_compress)
            if self.config.zram_compress is not None
            else None
        )
        self.processes: list[SimProcess] = list(processes)
        for p in self.processes:
            if p.compressibility != 1.0 and self.zram_compress is None:
                validate_compressibility(p.compressibility)
                raise ValueError(
                    "compressibility != 1.0 需要同时设置 SimConfig.zram_compress（ZramCompressConfig）"
                )
            if self.zram_compress is not None:
                validate_compressibility(p.compressibility)
        if free_kb is None:
            resident = sum(p.anon_kb + p.file_kb for p in self.processes if not p.killed)
            free_kb = self.config.mem_total_kb - resident
            if free_kb < 0:
                raise ValueError("进程驻留内存超过 mem_total_kb，请显式传入 free_kb")
        self.free_kb = free_kb
        self.zram_used_kb = sum(p.zram_kb for p in self.processes if not p.killed)
        self.zram_peak_kb = self.zram_used_kb
        self.last_kill_ts_ms: int | None = None
        self.kill_count = 0
        # 策略模式用的 /proc/vmstat 近似累计计数与决策统计
        self.pgscan = 0
        self.pgsteal = 0
        # 连续 direct_reclaim 步的累计卡顿时长（按 SimConfig.direct_reclaim_step_ms 累加，非 direct 步清零）
        self.direct_reclaim_ms = 0.0
        self.lmkd_kills = 0
        self.lmkd_reason_counts: dict[str, int] = {}
        self.lmkd_peak_level = NONE
        self.history: list[StepResult] = []

    # ---------- 查询 ----------
    @property
    def watermarks(self) -> dict[str, int]:
        return {"min": self.config.min_watermark_kb, "low": self.config.low_watermark_kb}

    def alive_processes(self) -> list[SimProcess]:
        return [p for p in self.processes if not p.killed]

    @property
    def psi_some_avg10(self) -> float:
        """当前 some avg10（PSI 未启用时为 0.0）。"""
        return self.psi.some_avg10 if self.psi is not None else 0.0

    @property
    def psi_full_avg10(self) -> float:
        """当前 full avg10（PSI 未启用时为 0.0）。"""
        return self.psi.full_avg10 if self.psi is not None else 0.0

    # ---------- 回收阶梯 ----------
    def _reclaim_file(self, target_kb: int) -> int:
        """回收 cached/frozen 进程的文件页：按 oom_score_adj 从高到低、同分 pid 从小到大。"""
        need = target_kb - self.free_kb
        if need <= 0:
            return 0
        reclaimed = 0
        candidates = [
            p
            for p in self.processes
            if not p.killed and p.state in RECLAIMABLE_STATES and p.file_kb > 0
        ]
        candidates.sort(key=lambda p: (-p.oom_score_adj, p.pid))
        for p in candidates:
            if need <= 0:
                break
            take = min(p.file_kb, need)
            p.file_kb -= take
            p.evicted_kb += take
            self.free_kb += take
            reclaimed += take
            need -= take
        return reclaimed

    def _ratio_for(self, p: SimProcess) -> float:
        """该进程的有效压缩比（7.19）：未设 zram_compress 时等于全局 compress_ratio，否则按可压缩比例折算。"""
        if self.zram_compress is None:
            return self.config.compress_ratio
        return self.zram_compress.effective_ratio(
            self.config.compress_ratio, p.compressibility
        )

    def _swap_out(self, target_kb: int) -> tuple[int, float]:
        """把 cached/frozen 进程的匿名页换出到 zram，返回 `(换出的原始匿名页 kB 总量, 非线性压缩耗时 ms)`。

        - 7.19：等效压缩比按进程取（`_ratio_for(p)`，未设 `zram_compress` 或 c = 1.0 时等于全局
          `compress_ratio`）；`zram_compress.order == "cost"` 时候选按每净释放 kB 的压缩代价升序
          （同价按 `(-oom_score_adj, pid)`），否则沿用 `(-oom_score_adj, pid)`；
        - 每换出一个进程的 `x` kB，若启用 `zram_compress` 则累加 `compress_ms(x, p.compressibility)`，
          最后 round 3 返回（未启用恒 0.0）。
        """
        model = self.zram_compress
        base_ratio = self.config.compress_ratio
        swapped = 0
        compress_ms = 0.0
        candidates = [
            p
            for p in self.processes
            if not p.killed and p.state in RECLAIMABLE_STATES and p.anon_kb > 0
        ]
        if model is not None and model.order == ORDER_COST:
            candidates.sort(
                key=lambda p: (
                    model.cost_per_freed_kb(base_ratio, p.compressibility),
                    -p.oom_score_adj,
                    p.pid,
                )
            )
        else:
            candidates.sort(key=lambda p: (-p.oom_score_adj, p.pid))
        for p in candidates:
            need = target_kb - self.free_kb
            if need <= 0:
                break
            zram_free_kb = self.config.zram_limit_kb - self.zram_used_kb
            if zram_free_kb <= 0:
                break
            ratio = self._ratio_for(p)
            # 换出 x kB 原始页净释放 x - floor(x/ratio)，按 x_need 估算刚好补足 need 的量
            x_need = math.ceil(need * ratio / (ratio - 1.0))
            orig_capacity = int(zram_free_kb * ratio)
            x = min(p.anon_kb, x_need, orig_capacity)
            if x <= 0:
                break
            cost = int(x / ratio)
            if cost > zram_free_kb:
                cost = zram_free_kb
            p.anon_kb -= x
            p.swapped_kb += x
            p.zram_kb += cost
            self.zram_used_kb += cost
            if self.zram_used_kb > self.zram_peak_kb:
                self.zram_peak_kb = self.zram_used_kb
            self.free_kb += x - cost
            swapped += x
            if model is not None:
                compress_ms += model.compress_ms(x, p.compressibility)
        return swapped, round(compress_ms, 3)

    # ---------- LMKD 路径 ----------
    def _kill_allowed(self, ts_ms: int) -> bool:
        if self.last_kill_ts_ms is None:
            return True
        return ts_ms - self.last_kill_ts_ms >= self.config.kill_timeout_ms

    def _pick_victim(self) -> SimProcess | None:
        cfg = self.config
        table = {
            p.pid: p
            for p in self.processes
            if not p.killed and p.oom_score_adj >= cfg.reclaim_adj_threshold
        }
        if not table:
            return None
        candidates = [
            {
                "pid": p.pid,
                "name": p.name,
                "oom_score_adj": p.oom_score_adj,
                "rss_kb": p.anon_kb + p.file_kb,
            }
            for p in table.values()
        ]
        chosen = select_victim(candidates, kill_heaviest=cfg.kill_heaviest)
        if chosen is None:
            return None
        return table[chosen["pid"]]

    def _kill(self, victim: SimProcess, ts_ms: int) -> int:
        """杀掉进程：释放常驻 anon + file + 它占用的 zram 压缩空间。"""
        freed = victim.anon_kb + victim.file_kb + victim.zram_kb
        self.free_kb += freed
        self.zram_used_kb -= victim.zram_kb
        victim.zram_kb = 0
        victim.anon_kb = 0
        victim.file_kb = 0
        victim.evicted_kb = 0
        victim.killed = True
        # 被杀进程的热度一并清掉（7.17：heat_by_pid 只保留存活进程）
        self.heat_by_pid.pop(victim.pid, None)
        self.last_kill_ts_ms = ts_ms
        self.kill_count += 1
        return freed

    # ---------- 策略模式（SimConfig.lmkd）辅助 ----------
    def _swap_used_kb(self) -> int:
        """当前被换出到 zram 的原始匿名页总量（被杀进程的换出页随进程释放）。"""
        return sum(p.swapped_kb for p in self.processes if not p.killed)

    def _refault_file(self, limit_kb: int) -> int:
        """把最多 limit_kb 的已回收文件页回读为常驻文件页（workingset refault），返回实际回读 kB。

        候选为 `evicted_kb > 0` 的 cached/frozen 存活进程，按 oom_score_adj 降序、pid 升序取；
        回读的页重新占用物理内存（`free_kb -= x`，触底钳制为 0，缺口留给随后的水位判定 / 回收处理）。
        """
        if limit_kb <= 0:
            return 0
        remaining = limit_kb
        total = 0
        candidates = [
            p
            for p in self.processes
            if not p.killed and p.state in RECLAIMABLE_STATES and p.evicted_kb > 0
        ]
        candidates.sort(key=lambda p: (-p.oom_score_adj, p.pid))
        for p in candidates:
            if remaining <= 0:
                break
            x = min(p.evicted_kb, remaining)
            p.evicted_kb -= x
            p.file_kb += x
            total += x
            remaining -= x
        if total > 0:
            self.free_kb = max(0, self.free_kb - total)
        return total

    def _file_cache_pages(self) -> int:
        """当前 file-backed pagecache 页数（近似：全部存活进程 file_kb 之和按页大小向上取整）。"""
        page_kb = self.config.refault.page_kb if self.config.refault is not None else 4
        total_file_kb = sum(p.file_kb for p in self.processes if not p.killed)
        return kb_to_pages(total_file_kb, page_kb)

    def _apply_swap_in(self, p: SimProcess, x: int) -> int:
        """把一个进程的 `x` kB 原始匿名页从 zram 换回（账本回退），返回释放的压缩块 kB `c`。

        取完该进程仍在 zram 的页（`x >= orig_backed`）时 `c = zram_kb`（零头一起释放），否则
        `c = min(zram_kb, int(x / ratio))`（与 `_swap_out` 的 `int(x / ratio)` 截断对称）。
        `ratio` 取该进程的有效压缩比（`_ratio_for(p)`，7.19；未设 zram_compress 时等于全局 compress_ratio）。
        """
        ratio = self._ratio_for(p)
        orig_backed = min(p.swapped_kb, math.ceil(p.zram_kb * ratio))
        if x >= orig_backed:
            c = p.zram_kb
        else:
            c = min(p.zram_kb, int(x / ratio))
        p.swapped_kb -= x
        p.zram_kb -= c
        p.anon_kb += x
        self.zram_used_kb -= c
        return c

    def _swap_in(self, limit_kb: int) -> tuple[int, float]:
        """把最多 limit_kb 原始匿名页从 zram 换入回 cached/frozen 进程（swap-in fault），返回 `(换入 kB, 解压耗时 ms)`。

        - 候选为 `zram_kb > 0`（仍在 zram 里有压缩块）的 cached/frozen 存活进程，按 oom_score_adj 降序、
          pid 升序取（与 `_swap_out` / `_refault_file` 同口径）；
        - 每个进程当前在 zram 里的原始页估计 `orig_backed = min(swapped_kb, ceil(zram_kb × ratio))`，
          ratio 取该进程的有效压缩比（`_ratio_for(p)`，7.19；未设 zram_compress 时等于全局 compress_ratio）；
          换入 `x = min(remaining, orig_backed)` 原始页：取完（`x >= orig_backed`）时释放它全部 `zram_kb`，
          否则释放 `c = min(zram_kb, int(x / ratio))`（与 `_swap_out` 的 `int(x / ratio)` 截断对称）；
        - 账本：`anon_kb += x`、`swapped_kb -= x`、`zram_kb -= c`、`zram_used_kb -= c`，
          空闲净减 `x − c`（恢复 x kB 物理页、释放 c kB 压缩块），触底钳制为 0（缺口留给随后的水位判定）；
        - 7.19：若启用 zram_compress，每进程换入 x kB 累加 `decompress_ms(x, p.compressibility)`
          （解压 + 不可压缩页拷贝），round 3 返回；未启用恒 0.0。
        """
        if limit_kb <= 0:
            return 0, 0.0
        model = self.zram_compress
        remaining = limit_kb
        total_orig = 0
        total_comp = 0
        decompress_ms = 0.0
        candidates = [
            p
            for p in self.processes
            if not p.killed and p.state in RECLAIMABLE_STATES and p.zram_kb > 0
        ]
        candidates.sort(key=lambda p: (-p.oom_score_adj, p.pid))
        for p in candidates:
            if remaining <= 0:
                break
            ratio = self._ratio_for(p)
            orig_backed = min(p.swapped_kb, math.ceil(p.zram_kb * ratio))
            if orig_backed <= 0:
                continue
            x = min(remaining, orig_backed)
            c = self._apply_swap_in(p, x)
            total_orig += x
            total_comp += c
            remaining -= x
            if model is not None:
                decompress_ms += model.decompress_ms(x, p.compressibility)
        if total_orig > 0:
            self.free_kb = max(0, self.free_kb - (total_orig - total_comp))
        return total_orig, round(decompress_ms, 3)

    def _collect_accesses(self, accesses: Iterable[tuple[int, int]]) -> dict[int, int]:
        """把本步访问事件 `[(pid, kb), ...]` 合并成 `{pid: kb}`：同一 pid 多条累加，`kb <= 0` 忽略，负值报错。"""
        events: dict[int, int] = {}
        for pid, kb in accesses:
            if kb < 0:
                raise ValueError("accesses 的访问量不能为负")
            if kb > 0:
                events[pid] = events.get(pid, 0) + kb
        return events

    def _swap_in_by_heat(self, events: dict[int, int]) -> tuple[int, float]:
        """按访问热度的事件驱动换入（7.17）：先推进各存活进程热度，再对每个有访问的进程按换入率换回。

        - 热度更新对全部存活进程执行（无访问 / 非 cached·frozen / 无已换出页 → 密度 0，只按 decay 衰减）；
          事件里的未知 pid、被杀进程不参与（不会建热度、不会换入）；
        - 换入候选为 `zram_kb > 0` 且有访问事件的 cached/frozen 存活进程（按 `(-adj, pid)` 遍历保证确定性）；
        - 每进程 `x = fault_kb(heat, accessed_kb, orig_backed)`，账本回退复用 `_apply_swap_in`；
          `orig_backed` 的 ratio 取该进程的有效压缩比（`_ratio_for(p)`，7.19）；
        - 空闲净减 `Σ(x − c)`，触底钳制为 0；返回 `(本步换入原始匿名页 kB 合计, 解压耗时 ms)`，
          7.19 启用 zram_compress 时解压耗时按 `decompress_ms(x, p.compressibility)` 累加后 round 3。
        """
        model = self.swap_in_heat
        if model is None:
            return 0, 0.0
        zram_model = self.zram_compress
        # 1) 热度推进（对全部存活进程：没有访问就只衰减）
        for p in self.processes:
            if p.killed:
                continue
            if p.state in RECLAIMABLE_STATES:
                accessed = events.get(p.pid, 0)
                swapped = p.swapped_kb
            else:
                accessed = 0
                swapped = 0
            heat = model.next_heat(self.heat_by_pid.get(p.pid, 0.0), accessed, swapped)
            self.heat_by_pid[p.pid] = heat
            if heat > self.heat_peak:
                self.heat_peak = heat
        # 2) 按热度换入（只换有访问事件的 cached/frozen 进程）
        candidates = [
            p
            for p in self.processes
            if not p.killed
            and p.state in RECLAIMABLE_STATES
            and p.zram_kb > 0
            and events.get(p.pid, 0) > 0
        ]
        candidates.sort(key=lambda p: (-p.oom_score_adj, p.pid))
        total_orig = 0
        total_comp = 0
        decompress_ms = 0.0
        for p in candidates:
            orig_backed = min(p.swapped_kb, math.ceil(p.zram_kb * self._ratio_for(p)))
            if orig_backed <= 0:
                continue
            x = model.fault_kb(
                self.heat_by_pid.get(p.pid, 0.0), events.get(p.pid, 0), orig_backed
            )
            if x <= 0:
                continue
            c = self._apply_swap_in(p, x)
            total_orig += x
            total_comp += c
            if zram_model is not None:
                decompress_ms += zram_model.decompress_ms(x, p.compressibility)
        if total_orig > 0:
            self.free_kb = max(0, self.free_kb - (total_orig - total_comp))
        return total_orig, round(decompress_ms, 3)

    def _mem_available_kb(self) -> int:
        """教学近似 MemAvailable = 空闲 + cached/frozen 存活进程剩余文件页（不含 active、不含可换出匿名页）。"""
        reclaimable_file_kb = sum(
            p.file_kb for p in self.processes if not p.killed and p.state in RECLAIMABLE_STATES
        )
        return min(self.config.mem_total_kb, self.free_kb + reclaimable_file_kb)

    def _update_vmstat(
        self, action: str, reclaimed_file_kb: int, swapped_kb: int, alloc_kb: int
    ) -> None:
        """累计 /proc/vmstat 的 pgscan / pgsteal 近似计数，供 LmkdStrategy 算 thrashing。

        - kswapd 步：scan = steal = 本轮实际回收量（文件页 + 换出原始页），不产生抖动；
        - direct_reclaim 步：在同样 steal 之外，还为本次 alloc_kb 扫描了未能回收的页
          （scan = steal + alloc_kb）——同步回收效率差、反复扫描时 thrashing 才会亮。
        """
        steal = reclaimed_file_kb + swapped_kb
        if action == OK and steal == 0:
            return
        scan = steal
        if action == DIRECT_RECLAIM:
            scan = steal + alloc_kb
        self.pgscan += scan
        self.pgsteal += steal

    def _record_decision(self, decision: LmkdReclaimDecision) -> None:
        self.lmkd_reason_counts[decision.reason] = (
            self.lmkd_reason_counts.get(decision.reason, 0) + 1
        )
        if decision.level > self.lmkd_peak_level:
            self.lmkd_peak_level = decision.level

    def _find_alive(self, pid: int) -> SimProcess | None:
        for p in self.processes:
            if p.pid == pid and not p.killed:
                return p
        return None

    # ---------- 主流程 ----------
    def step(
        self,
        alloc_kb: int,
        ts_ms: int,
        *,
        accesses: Iterable[tuple[int, int]] = (),
    ) -> StepResult:
        """分配 alloc_kb 内存并推进一次回收；返回本次结果并记入 history。

        `accesses` 是 7.17 的事件驱动换入输入：本步被访问的已换出页 `[(pid, kb), ...]`（同一 pid 累加），
        只在 `SimConfig.swap_in_heat` 模式下有效；非空事件但未开热度模式、或 kb 为负时在任何状态变更前
        抛 ValueError。
        """
        if alloc_kb < 0:
            raise ValueError("alloc_kb 不能为负")
        events = self._collect_accesses(accesses)
        if events and self.swap_in_heat is None:
            raise ValueError(
                "accesses 事件需要同时设置 SimConfig.swap_in_heat（事件驱动换入率）"
            )
        cfg = self.config
        # 空闲不会为负：触底为 0 表示继续分配只能靠"回收出内存"来满足（真实系统此时是持续
        # direct reclaim / 触发内核 OOM，模型用 blocked_reason 标记）
        self.free_kb = max(0, self.free_kb - alloc_kb)

        # workingset refault：已回收的 cached/frozen 文件页被再次访问，缺页回读为常驻文件页
        refault_kb = 0
        if cfg.refault_kb_per_step > 0:
            refault_kb = self._refault_file(cfg.refault_kb_per_step)
            if refault_kb > 0 and cfg.refault is not None:
                page_kb = cfg.refault.page_kb
                self.workingset_refault_pages += kb_to_pages(refault_kb, page_kb)

        # zram swap-in 缺页（knowledge/12 7.13 / 7.17）：被换出的 cached/frozen 匿名页再次被访问 → 从 zram
        # 解压换入回物理内存（压缩块释放、空闲净减 x − c），空闲下降会直接进入本步的水位判定（可能立刻再换出）。
        # 开了 swap_in_heat 时走事件驱动换入率（events 已合并）；否则走旧的固定预算 fault_kb_per_step。
        swap_in_kb = 0
        # 7.19：本步换入的非线性解压 + 拷贝耗时 ms（未设 zram_compress 恒 0.0）
        zram_decompress_ms = 0.0
        if cfg.swap_in is not None:
            if self.swap_in_heat is not None:
                swap_in_kb, zram_decompress_ms = self._swap_in_by_heat(events)
            elif cfg.swap_in.fault_kb_per_step > 0:
                swap_in_kb, zram_decompress_ms = self._swap_in(cfg.swap_in.fault_kb_per_step)
            if swap_in_kb > 0:
                self.swap_in_pages += kb_to_pages(swap_in_kb, cfg.swap_in.page_kb)

        action = reclaim_action(self.free_kb, self.watermarks)

        reclaimed_file_kb = 0
        swapped_kb = 0
        # 7.19：本步换出的非线性压缩耗时 ms（含下方反压换出；未设 zram_compress 恒 0.0）
        zram_compress_ms = 0.0
        if action != OK:
            # 无论 kswapd 还是 direct reclaim，都把空闲拉回到 low 水位
            reclaimed_file_kb = self._reclaim_file(cfg.low_watermark_kb)
            swapped_kb, zram_compress_ms = self._swap_out(cfg.low_watermark_kb)

        # PSI 动态：每步按回收动作更新 some/full（两种模式共用）
        psi_some = 0.0
        psi_full = 0.0
        psi_level = NONE
        psi_triggered = False
        if self.psi is not None:
            psi_some, psi_full = self.psi.observe(action)

        # PSI 反压回收：压力达阈值且空闲低于目标水位 → 提前按同一阶梯（文件页 → zram 换出）回收
        backpressure = False
        bp_file_kb = 0
        bp_swapped_kb = 0
        if (
            self.backpressure is not None
            and self.psi is not None
            and self.backpressure.triggered(psi_some, psi_full)
        ):
            bp_target = self.backpressure.target_free_kb(cfg.low_watermark_kb)
            if self.free_kb < bp_target:
                backpressure = True
                bp_file_kb = self._reclaim_file(bp_target)
                bp_swapped_kb, bp_zram_compress_ms = self._swap_out(bp_target)
                zram_compress_ms = round(zram_compress_ms + bp_zram_compress_ms, 3)
                reclaimed_file_kb += bp_file_kb
                swapped_kb += bp_swapped_kb

        # 换出代价（knowledge/12 7.9 / 7.10）：有效模型 = SimConfig.swap_cost，或由旧反压系数回退
        # （scope=backpressure）。scope="all" 时常规换出（swapped_kb 中非反压部分）与反压换出一起
        # 计代价；scope="backpressure" 时只计反压换出。计代价时点在 _update_vmstat / refault /
        # 策略 decide 之前——策略本步读到的是计代价后的 some。
        swap_compress_ms = 0.0
        bp_compress_ms = 0.0
        swap_cost_some_applied = 0.0
        if self.swap_cost is not None and self.psi is not None:
            regular_swapped_kb = swapped_kb - bp_swapped_kb
            charged_kb = self.swap_cost.charged_kb(regular_swapped_kb, bp_swapped_kb)
            swap_compress_ms = self.swap_cost.compress_ms(charged_kb)
            bp_compress_ms = self.swap_cost.compress_ms(bp_swapped_kb)
            cost_some = self.swap_cost.swap_cost_some(charged_kb)
            if cost_some > 0.0:
                psi_some = self.psi.add_some(cost_some)
                swap_cost_some_applied = cost_some

        # 换入代价（knowledge/12 7.13）：解压耗时 + some 增量，叠加时点在 observe / 换出代价之后、
        # 策略 decide 之前——不改本步反压判定，但会进入本步 psi_level 与策略输入
        swap_in_ms = 0.0
        swap_in_cost_some_applied = 0.0
        if self.swap_in is not None and swap_in_kb > 0:
            swap_in_ms = self.swap_in.decompress_ms(swap_in_kb)
            swap_in_some = self.swap_in.swap_in_some(swap_in_kb)
            if swap_in_some > 0.0 and self.psi is not None:
                psi_some = self.psi.add_some(swap_in_some)
                swap_in_cost_some_applied = swap_in_some

        # zram 非线性压缩 CPU 代价反馈（knowledge/12 7.21）：本步全部换出（常规 + 反压）的非线性压缩耗时
        # zram_compress_ms 按系数 some_per_compress_ms 折成 some avg10 增量（zram_compress.cost_some），经
        # add_some 叠加。叠加点在换出代价 / 换入代价之后、策略 decide 之前——不改本步反压判定，但会进入
        # 本步 psi_level、策略输入与下一步的 observe 起点；系数 0 / 未设 zram_compress / 无 psi / 本步没换出
        # 时恒 0.0 且不调用 add_some（不刷峰值）。
        zram_compress_cost_some_applied = 0.0
        if (
            self.zram_compress is not None
            and self.psi is not None
            and zram_compress_ms > 0.0
        ):
            zc_some = self.zram_compress.cost_some(zram_compress_ms)
            if zc_some > 0.0:
                psi_some = self.psi.add_some(zc_some)
                zram_compress_cost_some_applied = zc_some

        # vmstat 近似累计（策略模式读，非策略模式只记账不影响行为）
        self._update_vmstat(action, reclaimed_file_kb, swapped_kb, alloc_kb)
        # 连续 direct reclaim 卡顿时长（策略模式传给 MemorySample.direct_reclaim_ms）
        if action == DIRECT_RECLAIM:
            self.direct_reclaim_ms = round(
                self.direct_reclaim_ms + cfg.direct_reclaim_step_ms, 3
            )
        else:
            self.direct_reclaim_ms = 0.0

        # workingset refault：lmkd 窗口口径的 thrashing 百分比。
        # - 默认（pgscan 口径 / 无策略）：在这里 observe，只做诊断（策略模式取配置基线阈值）；
        # - lmkd_thrashing_source="refault"：observe 由 LmkdStrategy.decide 用**有效阈值**执行一次
        #   （策略与诊断共享同一个 tracker），这里直接沿用策略的判定结果。
        refault_thrashing = 0
        if self.refault_tracker is not None and not self._strategy_uses_refault:
            thrash_limit = (
                self.strategy.config.thrashing_limit
                if self.strategy is not None
                else 100.0
            )
            refault_thrashing = self.refault_tracker.observe(
                ts_ms,
                self.workingset_refault_pages,
                self._file_cache_pages(),
                thrash_limit,
            )

        kills: list[KillEvent] = []
        blocked_reason: str | None = None
        mem_available_kb = 0
        lowmem = False
        direct_reclaim_stuck = False
        lmkd_thrashing_pct = 0.0
        lmkd_thrashing = False

        if self.strategy is not None:
            # ---- LMKD 策略模式：LmkdStrategy 一次 poll 最多杀一个进程 ----
            swap_free_kb = max(0, cfg.swap_total_kb - self._swap_used_kb())
            mem_available_kb = self._mem_available_kb()
            sample = MemorySample(
                now_ms=ts_ms,
                psi_some_avg10=psi_some,
                psi_full_avg10=psi_full,
                swap_total_kb=cfg.swap_total_kb,
                swap_free_kb=swap_free_kb,
                pgscan=self.pgscan,
                pgsteal=self.pgsteal,
                mem_available_kb=mem_available_kb,
                mem_total_kb=cfg.mem_total_kb,
                direct_reclaim_ms=self.direct_reclaim_ms,
                workingset_refault_pages=self.workingset_refault_pages,
                file_cache_pages=self._file_cache_pages(),
            )
            candidates = [
                {
                    "pid": p.pid,
                    "name": p.name,
                    "oom_score_adj": p.oom_score_adj,
                    "rss_kb": p.anon_kb + p.file_kb,
                }
                for p in self.processes
                if not p.killed
            ]
            decision = self.strategy.decide(sample, candidates)
            self._record_decision(decision)
            psi_level = decision.level
            psi_triggered = decision.level >= cfg.psi_kill_level
            lowmem = decision.lowmem
            direct_reclaim_stuck = decision.direct_reclaim_stuck
            lmkd_thrashing_pct = decision.thrashing_pct
            lmkd_thrashing = decision.thrashing
            if self._strategy_uses_refault:
                # 策略在 decide 里用有效阈值 observe 了共享 tracker（决策里保留的是 kill 前的值）
                refault_thrashing = int(round(decision.thrashing_pct))
            if decision.kill_allowed and decision.victim is not None:
                victim = self._find_alive(int(decision.victim["pid"]))
                if victim is not None:
                    freed = self._kill(victim, ts_ms)
                    self.lmkd_kills += 1
                    kills.append(
                        KillEvent(
                            ts_ms=ts_ms,
                            pid=victim.pid,
                            name=victim.name,
                            oom_score_adj=victim.oom_score_adj,
                            freed_kb=freed,
                            reason=f"lmkd_{decision.level_name}",
                        )
                    )
                    if self.psi is not None:
                        # kill 腾出内存后 stall 消失、lmkd 重新布防
                        psi_some, psi_full = self.psi.relieve()
                elif self.free_kb < cfg.min_watermark_kb:
                    blocked_reason = "no_victim"
            elif self.free_kb < cfg.min_watermark_kb:
                # 水位仍不足但策略不放行：保留策略给出的原因
                blocked_reason = decision.reason
        else:
            # ---- 旧路径：水位 + 可选 decide_kill_level(PSI) ----
            if self.psi is not None:
                psi_level = decide_kill_level(
                    self.free_kb,
                    cfg.mem_total_kb,
                    psi_some,
                    psi_full_avg10=psi_full,
                )
                psi_triggered = psi_level >= cfg.psi_kill_level

            first_attempt = True
            # 每轮重新判定：水位不足时连杀到 >= min；PSI 触发每步只多给一次尝试机会
            while self.free_kb < cfg.min_watermark_kb or (psi_triggered and first_attempt):
                first_attempt = False
                watermark_short = self.free_kb < cfg.min_watermark_kb
                if not self._kill_allowed(ts_ms):
                    blocked_reason = "kill_timeout"
                    break
                victim = self._pick_victim()
                if victim is None:
                    blocked_reason = "no_victim"
                    break
                freed = self._kill(victim, ts_ms)
                kills.append(
                    KillEvent(
                        ts_ms=ts_ms,
                        pid=victim.pid,
                        name=victim.name,
                        oom_score_adj=victim.oom_score_adj,
                        freed_kb=freed,
                        reason="direct_reclaim" if watermark_short else "psi_critical",
                    )
                )
                if self.psi is not None:
                    # kill 腾出内存后 stall 消失、lmkd 重新布防
                    psi_some, psi_full = self.psi.relieve()

        if kills and self.refault_tracker is not None and not self._strategy_uses_refault:
            # 与 lmkd 一致：击杀进程后重设 refault 窗口基线并清零上一窗口增长率
            self.refault_tracker.reset_after_kill(
                ts_ms, self.workingset_refault_pages, self._file_cache_pages()
            )

        result = StepResult(
            ts_ms=ts_ms,
            alloc_kb=alloc_kb,
            action=action,
            reclaimed_file_kb=reclaimed_file_kb,
            swapped_kb=swapped_kb,
            zram_used_kb=self.zram_used_kb,
            free_kb=self.free_kb,
            kills=tuple(kills),
            blocked_reason=blocked_reason,
            psi_some_avg10=psi_some,
            psi_full_avg10=psi_full,
            psi_level=LEVEL_NAMES[psi_level],
            psi_triggered=psi_triggered,
            backpressure=backpressure,
            backpressure_file_kb=bp_file_kb,
            backpressure_swapped_kb=bp_swapped_kb,
            backpressure_compress_ms=bp_compress_ms,
            mem_available_kb=mem_available_kb,
            direct_reclaim_ms=self.direct_reclaim_ms,
            lowmem=lowmem,
            direct_reclaim_stuck=direct_reclaim_stuck,
            refault_kb=refault_kb,
            workingset_refault_pages=self.workingset_refault_pages,
            refault_thrashing=refault_thrashing,
            lmkd_thrashing_pct=lmkd_thrashing_pct,
            lmkd_thrashing=lmkd_thrashing,
            swap_compress_ms=swap_compress_ms,
            swap_cost_some=swap_cost_some_applied,
            swap_in_kb=swap_in_kb,
            swap_in_pages=self.swap_in_pages,
            swap_in_ms=swap_in_ms,
            swap_in_cost_some=swap_in_cost_some_applied,
            zram_compress_ms=zram_compress_ms,
            zram_decompress_ms=zram_decompress_ms,
            zram_compress_cost_some=zram_compress_cost_some_applied,
        )
        self.history.append(result)
        return result

    def run(
        self,
        steps: Iterable[
            tuple[int, int] | tuple[int, int, Iterable[tuple[int, int]]]
        ],
    ) -> dict:
        """按 `steps` 顺序回放一串分配，返回 `summary()` 聚合结果。

        每一步是 `(ts_ms, alloc_kb)` 二元组，或 `(ts_ms, alloc_kb, accesses)` 三元组
        （knowledge/12 7.18 节：`accesses = [(pid, kb), ...]` 原样透传给 `step(..., accesses=...)`，
        用于事件驱动换入率；三元组的 `accesses` 可为任意可迭代对象 / 空元组）；
        其它长度的步骤抛 `ValueError`。
        """
        for item in steps:
            step = tuple(item)
            if len(step) == 2:
                ts_ms, alloc_kb = step
                self.step(alloc_kb, ts_ms)
            elif len(step) == 3:
                ts_ms, alloc_kb, accesses = step
                self.step(alloc_kb, ts_ms, accesses=accesses)
            else:
                raise ValueError(
                    "steps 的每一步必须是 (ts_ms, alloc_kb) 或 (ts_ms, alloc_kb, accesses)"
                )
        return self.summary()

    def summary(self) -> dict:
        results = self.history
        ok_steps = sum(1 for r in results if r.action == OK)
        kswapd_steps = sum(1 for r in results if r.action == KSWAPD)
        direct_steps = sum(1 for r in results if r.action == DIRECT_RECLAIM)
        return {
            "steps": len(results),
            "ok_steps": ok_steps,
            "kswapd_steps": kswapd_steps,
            "direct_reclaim_steps": direct_steps,
            "reclaimed_file_kb": sum(r.reclaimed_file_kb for r in results),
            "swapped_kb": sum(r.swapped_kb for r in results),
            "zram_used_kb": self.zram_used_kb,
            "zram_peak_kb": self.zram_peak_kb,
            "kills": self.kill_count,
            "killed_names": [p.name for p in self.processes if p.killed],
            "min_free_kb": min((r.free_kb for r in results), default=self.free_kb),
            "blocked_steps": sum(1 for r in results if r.blocked_reason is not None),
            "alive": sum(1 for p in self.processes if not p.killed),
            "psi_kills": sum(
                1 for r in results for k in r.kills if k.reason == "psi_critical"
            ),
            "psi_triggered_steps": sum(1 for r in results if r.psi_triggered),
            "psi_some_avg10": self.psi_some_avg10,
            "psi_full_avg10": self.psi_full_avg10,
            "psi_peak_some_avg10": self.psi.peak_some_avg10 if self.psi is not None else 0.0,
            "psi_peak_full_avg10": self.psi.peak_full_avg10 if self.psi is not None else 0.0,
            "backpressure_steps": sum(1 for r in results if r.backpressure),
            "backpressure_file_kb": sum(r.backpressure_file_kb for r in results),
            "backpressure_swapped_kb": sum(r.backpressure_swapped_kb for r in results),
            "backpressure_compress_ms": round(
                sum(r.backpressure_compress_ms for r in results), 3
            ),
            "swap_compress_ms": round(sum(r.swap_compress_ms for r in results), 3),
            "swap_cost_some": round(sum(r.swap_cost_some for r in results), 3),
            "lmkd_mode": self.strategy is not None,
            "lmkd_kills": self.lmkd_kills,
            "lmkd_reason_counts": dict(self.lmkd_reason_counts),
            "lmkd_peak_level": LEVEL_NAMES[self.lmkd_peak_level],
            "lmkd_lowmem_steps": sum(1 for r in results if r.lowmem),
            "lmkd_direct_reclaim_stuck_steps": sum(1 for r in results if r.direct_reclaim_stuck),
            "lmkd_min_available_kb": (
                min((r.mem_available_kb for r in results), default=0)
                if self.strategy is not None
                else 0
            ),
            "refault_kb": sum(r.refault_kb for r in results),
            "workingset_refault_pages": self.workingset_refault_pages,
            "refault_thrashing_pct": (
                self.refault_tracker.thrashing if self.refault_tracker is not None else 0
            ),
            "refault_max_thrashing_pct": (
                self.refault_tracker.max_thrashing if self.refault_tracker is not None else 0
            ),
            "refault_windows": (
                self.refault_tracker.windows if self.refault_tracker is not None else 0
            ),
            "evicted_file_kb": sum(p.evicted_kb for p in self.processes if not p.killed),
            "lmkd_thrashing_source": self.config.lmkd_thrashing_source,
            "lmkd_thrashing_steps": sum(1 for r in results if r.lmkd_thrashing),
            "lmkd_max_thrashing_pct": max(
                (r.lmkd_thrashing_pct for r in results), default=0.0
            ),
            "swap_in_kb": sum(r.swap_in_kb for r in results),
            "swap_in_pages": self.swap_in_pages,
            "swap_in_ms": round(sum(r.swap_in_ms for r in results), 3),
            "swap_in_cost_some": round(sum(r.swap_in_cost_some for r in results), 3),
            "swap_in_steps": sum(1 for r in results if r.swap_in_kb > 0),
            "swap_in_heat_mode": self.swap_in_heat is not None,
            "swap_in_heat_peak": round(self.heat_peak, 6),
            "zram_compress_ms": round(sum(r.zram_compress_ms for r in results), 3),
            "zram_decompress_ms": round(sum(r.zram_decompress_ms for r in results), 3),
            "zram_compress_cost_some": round(
                sum(r.zram_compress_cost_some for r in results), 3
            ),
        }
