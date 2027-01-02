"""整机水位与 cgroup 限额（memcg）的联动层：`memory.low` 保护 + 跨组共享 zram 回收 + 整机 PSI（教学模型）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.8 节（模型的整机汇总口径）；`knowledge/12-end-to-end-reclaim-simulation.md` 第 8 节。

`memcg.py` 的 `MemcgSimulator` 只管**组内**：本步收到 charge（或换入）的组超过 `memory.high` / `memory.max`
就在**该组内**回收 / OOM，宿主空闲 `free_kb` 只做台账；`reclaim_sim.py` 的 `MemorySimulator` 只管**整机**：
一个全局 `free_kb` + 整机水位 → 全局回收 → LMKD。真机上这两层是叠在一起的：整机空闲跌破 low 水位时
kswapd 触发**全局回收**，跨所有 cgroup 扫描——但 `memory.low` 给每个组一份**软保护**：组 usage 不超过
`memory.low` 时，全局回收（父组 / 兄弟组视角）尽量不从它拿页。本模块把这层联动补上：

- `MemcgGroupConfig.low_kb`（`memory.low`，默认 0 = 不保护）：组内限额检查**不看**它（自己的 high / max
  触发的回收不受 low 保护，与内核口径一致——low 是「别人回收时对我的保护」）；
- `GlobalLinkConfig`：整机水位 `min_kb` / `low_kb`（要求 `low_kb >= min_kb >= 0`，默认 0 / 0 = 不启用整机
  联动：整机判定恒为 ok、不做全局回收）、`protect_low`（默认 True：全局回收遵守各组 `memory.low`；False =
  忽略各组 low_kb、按组配置顺序扫供体）、整机 PSI 动态配置 `psi`（`/proc/pressure/memory` 口径，独立于各组
  `memory.pressure` 的 `PsiDynamics`）；整机换出代价系数 `compress_ms_per_mb` / `swap_cost_some_per_mb`（默认
  0.0 = 不计代价，与 `MemcgConfig` 同口径）：全局回收每换出 `s` kB 原始匿名页折成
  `compress_ms = round(s × 系数 / 1024, 3)`（纯记账，进 `GlobalLinkStep` 与 `summary()`）与
  `swap_cost_some = round(s × 系数 / 1024, 3)`（`sys_psi.observe(action)` 之后经 `sys_psi.add_some` 叠加到
  整机 some avg10，不改 full 与连续 direct 计数）；
- `MemcgGlobalLink.step(charges, ts_ms)` 每步三段：
  1. **组内结算**：直接调用 `MemcgSimulator.step(charges, ts_ms)`——charge、组内换入、各组 high / max
     限额回收、组内 OOM（含 `oom_group` 整组杀）、组 PSI 全部照旧（`link.sim` 可继续做
     `usage_kb / events / group_psi` 查询）；
  2. **整机水位判定**：`watermark.reclaim_action(sim.free_kb, {"min": min_kb, "low": low_kb})`，得到
     `ok / kswapd / direct_reclaim`（与 `reclaim_sim` 同口径，读的是组内结算**之后**的宿主空闲）；
  3. **全局回收（仅 action != ok）**：目标把宿主空闲补到整机 `low_kb` 水位，跨组按「文件页 → 匿名页换出」
     两段阶梯回收：
     - 供体计划：对每个组算未保护余量 `excess = usage_kb(group) − (组 low_kb if protect_low else 0)`；
       `protect_low=True` 且 `usage <= low_kb` 的组进 `protected_groups`（整机回收跳过）；其余按
       `(−excess, 组配置顺序)` 排成供体顺序——未保护余量越大的组越先被回收，同量按配置顺序；
     - 阶梯一（文件页，1:1）：按供体顺序调用 `MemcgSimulator._reclaim_files(group, min(excess, gap))`，
       `gap = low_kb − sim.free_kb`；
     - 阶梯二（匿名页换出到共享 zram）：按供体顺序，把还差的 `gap` 折成原始页需求
       `x_need = ceil(gap × r / (r − 1))` 并回退到满足 `x − int(x / r) >= gap` 的最小 x（`x_need` 过冲收回），
       预算 `min(该组剩余 excess, x_need)` 调用 `MemcgSimulator._swap_out(group, budget)`；
     - 共享 zram：组内回收与整机回收共用同一个 `sim.zram_used_kb / zram_limit_kb / compress_ratio` 台账
       （整机回收也受 zram 上限约束，zram 满时换不出去，缺口留下）；
  4. **整机 PSI**：`sys_psi.observe(action)`（ok 衰减 / kswapd `+some_gain_kswapd` / direct
     `+some_gain_direct`，连续 `full_after_consecutive_direct` 步 direct 才累 full），随后把本步整机换出代价
     `swap_cost_some(swapped)` 经 `sys_psi.add_some` 叠加到整机 some（系数 0.0 时跳过、不发峰），进 `GlobalLinkStep`
     的 `sys_psi_some_avg10 / sys_psi_full_avg10` 与 `summary()` 的 `sys_psi_*` 键；组 PSI（`memory.pressure`）
     与整机 PSI（`/proc/pressure/memory`）是两份独立的账：组内 high / max 回收推高组 PSI，整机水位回收推高
     整机 PSI，互不折算；整机换出代价也只进整机账（不进组 `compress_ms` / 组 PSI）；
     7.26 起可选再接一段**非线性 zram 压缩**（`GlobalLinkConfig.zram_compress`，默认 `None` = 不启用）：阶梯二按
     各组 `MemcgGroupConfig.compressibility` 算有效压缩比 `r_eff = R / (R − c·(R − 1))`（`R = compress_ratio`）
     申请原始页并 `_swap_out(..., ratio=r_eff)`；本步换出的每 kB 再按 `ZramCompressModel.compress_ms(kb, c)`
     折成 `zram_compress_ms`（累计到 `GlobalLinkStep.zram_compress_ms` / `summary()["global_zram_compress_ms"]`），
     并把 `ZramCompressModel.cost_some(zram_compress_ms) = round(zram_compress_ms × some_per_compress_ms, 3)` 经
     `sys_psi.add_some` 叠加到整机 some（在**线性** `swap_cost_some` 的 `add_some` 之后，同样只在 > 0.0 时调用），
     记 `zram_compress_cost_some` / `summary()["global_zram_compress_cost_some"]`；线性的 `compress_ms` 账本口径
     不变（两本账并列，与 `reclaim_sim` 7.19 的 `swap_compress_ms` 与 `zram_compress_ms` 同口径）；
  5. **LMKD 兜底（7.29，`GlobalLinkConfig.lmkd: Optional[LinkLmkdConfig] = None`）**：整机回收（含线性换出代价与
     非线性 zram 压缩耗时的 `add_some`）之后若 `sim.free_kb < min_kb` 且配置了 `lmkd`，按 `reclaim_sim` 旧路径
     「水位不足 → 杀进程」的口径循环兜底：`_lmkd_kill_allowed(ts_ms)`（两次 kill 间隔 >= `kill_timeout_ms`，首次
     不受限；默认冷却会挡住同一步里的第二次 kill，`kill_timeout_ms=0` 才允许同步连杀）→ 跨**全部组**用
     `lmkd.select_victim` 从存活且 `oom_score_adj >= min_adj` 的成员里挑 victim（`kill_heaviest` 同 `reclaim_sim`）→
     `MemcgSimulator._kill` 释放其常驻 anon + file + zram 压缩块（`free_kb += freed`、`zram_used_kb -= zram_kb`，
     成员 `killed=True`、账本清零）→ 记一条 `GlobalLinkKill`（`reason="lmkd_under_min"`），每杀一次整机 PSI 调一次
     `relieve()`（`some/full × relief_factor`，重置连续 direct 计数，同 `reclaim_sim` / 组内 OOM）。`memory.low` 只拦
     整机回收、**不拦 LMKD**（受保护组里 `adj >= min_adj` 的成员照样可被杀）；LMKD 击杀不进组内 `memory.events`
     的 `oom / oom_kill` 计数、不动组 `memory.pressure`（那是组内 OOM 的账），也不进 `groups.<组>.killed_pids`；
     `under_min_kb = max(0, min_kb − sim.free_kb)` 是 **LMKD 兜底之后**的剩余缺口（冷却挡住
     `blocked_reason="kill_timeout"` / 没有 `adj >= min_adj` 的存活成员 `blocked_reason="no_victim"` 时仍会 > 0）。
     `lmkd=None`（默认）时与 7.28 之前逐字段一致：只记录缺口，不做整机杀进程。

`GlobalLinkStep.groups` 是 `MemcgSimulator.step()` 产出的各组快照（**组内结算后、整机回收前**的时点）；整机
回收只改成员账本与宿主空闲 / zram，不回写组快照——整机回收后的状态用 `link.sim.usage_kb(...)` /
`link.summary()` 读。`summary()` 在 `MemcgSimulator.summary()` 基础上追加 `global_* / under_min_steps /
sys_psi_*` 键（含整机换出代价 `global_compress_ms / global_swap_cost_some` 与两个系数快照），7.29 再追加
`lmkd_kills / lmkd_blocked_steps / lmkd_blocked_reason_counts / lmkd_killed_pids`（未配置 `lmkd` 时恒 0 / 0 / {} / []）。

教学简化（与真实内核的差距，见 knowledge/04 4.8 节）：
- 整机回收只做一轮扫描（每段阶梯每供体组各一次），不做 kswapd 的循环 / 优先级衰减 / 多轮 aging；
- `memory.low` 只按「usage 超过 low 的部分才可被回收」这一种口径建模，不建模内核里按组层级（父组 low 分给
  子组）与访问热度加权的保护权重；
- 全局回收的供体顺序是 `(−excess, 组配置顺序)`（组层），组内成员选择仍是 memcg 的 `(−oom_score_adj, pid)`；
- 整机回收不推进组 PSI、不产生 `memory.events` 计数（events 仍只按组内 high / max 触发计数）；
- 整机换出代价只记整机账（`global_compress_ms / global_swap_cost_some`，some 代价经 `add_some` 叠加整机 some），
  不计整机换入代价，也不与组内换出代价合并折算；
- 非线性 zram 压缩（7.26）：只作用于**整机回收**的阶梯二（组内 high / max 回收仍按 `compress_ratio` 线性折算，
  不读 `MemcgGroupConfig.compressibility`）；`ZramCompressConfig.order`（"adj" / "cost"）在整机层不生效——
  供体顺序仍是 `(−excess, 组配置顺序)`、组内成员选择仍是 `(−oom_score_adj, pid)`；
- `psi` 的 some / full 仍是 `PsiDynamics` 教学模型，不代表真机 10s / 60s / 300s 窗口；
- LMKD 兜底（7.29）只覆盖「整机回收 / 换出后 `free < min`」这一条水位路径：不做 PSI 等级驱动杀进程
  （`psi_kill_level` / `decide_kill_level`）、不接 `LmkdStrategy`（等级滞回 / thrashing / swap 余量 /
  `use_minfree_levels` / lowmem 兜底）、没有 `oom_group` 整组杀语义；被杀成员不回写组快照（`step.groups`）、
  不推进组 `memory.pressure`、不写 `memory.events`；整机 PSI 只在有 kill 的步才 `relieve()`；
- 所有默认值（水位、zram 上限、压缩比、PSI 增益）都是教学取值，不是真机标定。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .lmkd import select_victim
from .memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgGroupStep,
    MemcgMember,
    MemcgSimulator,
)
from .psi_dynamics import PsiDynamics, PsiDynamicsConfig
from .watermark import DIRECT_RECLAIM, KSWAPD, OK, reclaim_action
from .zram_compress import (
    ZramCompressConfig,
    ZramCompressModel,
    validate_zram_compress_config,
)


# 7.29：LMKD 兜底击杀的 reason（`GlobalLinkKill.reason` 恒为此值；全局唯一的杀进程原因就是补不满 min 水位）
LMKD_UNDER_MIN_REASON = "lmkd_under_min"


@dataclass(frozen=True)
class LinkLmkdConfig:
    """整机补不满 min 水位时的 LMKD 兜底杀进程配置（教学模型，对齐 `reclaim_sim` 旧路径的水位不足杀进程口径）。

    - `min_adj`：可被杀成员的最低 `oom_score_adj`（默认 900，同 `reclaim_sim.SimConfig.reclaim_adj_threshold` /
      `memcg.MemcgConfig.kill_adj`），必须在 `[0, 1000]` 之间（`min_adj 必须在 [0, 1000] 之间`）；
    - `kill_timeout_ms`：两次 LMKD 击杀的最小时间间隔（毫秒，默认 1000、`>= 0`：`kill_timeout_ms 不能为负`）；
      首次击杀不受限制；同一步内默认冷却会挡住第二次 kill，只有 `kill_timeout_ms = 0` 才允许同步连杀；
    - `kill_heaviest`：同 `oom_score_adj` 时是否优先杀 rss（`anon_kb + file_kb`）最大的（透传
      `lmkd.select_victim`，默认 True；必须传 bool：`kill_heaviest 必须是 bool`）。
    """

    min_adj: int = 900
    kill_timeout_ms: int = 1000
    kill_heaviest: bool = True

    def __post_init__(self) -> None:
        validate_link_lmkd_config(self)


def validate_link_lmkd_config(config: LinkLmkdConfig) -> None:
    """校验 `LinkLmkdConfig`：`min_adj` 范围 / `kill_timeout_ms` 非负 / `kill_heaviest` 为 bool。"""
    if not (0 <= config.min_adj <= 1000):
        raise ValueError("min_adj 必须在 [0, 1000] 之间")
    if config.kill_timeout_ms < 0:
        raise ValueError("kill_timeout_ms 不能为负")
    if not isinstance(config.kill_heaviest, bool):
        raise ValueError("kill_heaviest 必须是 bool")


@dataclass(frozen=True)
class GlobalLinkConfig:
    """整机水位联动配置（教学默认值：`min_kb = low_kb = 0` → 不启用整机联动）。

    - `min_kb`：整机 min 水位（`free < min` → `direct_reclaim`；全局回收后仍不足的部分记入 `under_min_kb`）；
    - `low_kb`：整机 low 水位（`min <= free < low` → `kswapd`；全局回收的目标就是把空闲补到 `low_kb`）；
      要求 `low_kb >= min_kb` 且两者非负；
    - `protect_low`：True（默认）时全局回收遵守各组 `MemcgGroupConfig.low_kb`（`usage <= low` 的组跳过、
      组最多被回收 `usage − low_kb`）；False 时忽略各组 low_kb（视作 0），供体仍按 `(−excess, 组顺序)` 排；
      必须传 bool；
    - `psi`：整机 PSI（`/proc/pressure/memory`，`psi_dynamics.PsiDynamicsConfig`），由整机回收动作驱动
      （`observe(action)`），与各组 `memory.pressure` 的 `PsiDynamics` 相互独立；
    - `compress_ms_per_mb`：整机换出代价系数（默认 0.0 = 不计代价）——全局回收每换出 1 MB（1024 kB）原始匿名页
      折算成多少毫秒 zram 压缩 CPU 耗时，累计到 `GlobalLinkStep.compress_ms` 与 `summary()["global_compress_ms"]`；
    - `swap_cost_some_per_mb`：整机换出代价系数（默认 0.0 = 不计代价）——全局回收每换出 1 MB 原始匿名页额外把
      整机 some avg10 推高多少个百分点（`observe(action)` 之后经 `add_some` 叠加并封顶），累计到
      `summary()["global_swap_cost_some"]`。两个系数都要求 `>= 0` 且不是 NaN（`不能为负`）。
    - `zram_compress`：非线性 zram 压缩配置（`zram_compress.ZramCompressConfig`，默认 `None` = 不启用，
      7.26）：设置后整机回收阶梯二按各组 `MemcgGroupConfig.compressibility` 的有效压缩比 `r_eff` 申请原始页
      并 `_swap_out(..., ratio=r_eff)`，本步换出按 `compress_ms(kb, c)` 折成 `zram_compress_ms`、
      按 `cost_some(zram_compress_ms) = round(zram_compress_ms × some_per_compress_ms, 3)` 叠加到整机 some
      （在 swap_cost_some 之后）；构造时用 `validate_zram_compress_config` 校验（order 非法 / 系数为负或 NaN
      都会 `ValueError`）。组内 high / max 回收不看它。加在字段表末尾（`swap_cost_some_per_mb` 之后）以保持
      旧位置参数兼容。
    - `lmkd`：LMKD 兜底配置（`LinkLmkdConfig(min_adj=900, kill_timeout_ms=1000, kill_heaviest=True)`，默认
      `None` = 不做整机杀进程，7.29）。设置后：整机回收（含换出代价 / 非线性 zram 压缩的 `add_some`）之后若
      `sim.free_kb < min_kb`，就跨全部组挑 `oom_score_adj >= min_adj` 的存活成员按 `lmkd.select_victim` 杀掉并
      把释放量加到宿主空闲，杀到 `>= min_kb` 或冷却挡住（`kill_timeout`）/ 无候选（`no_victim`）为止；
      `memory.low` 保护只拦整机回收、不拦 LMKD。构造时 `validate_link_lmkd_config` 校验（`min_adj 必须在
      [0, 1000] 之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`）。加在字段表末尾（`zram_compress`
      之后）以保持旧位置参数兼容。
    """

    min_kb: int = 0
    low_kb: int = 0
    protect_low: bool = True
    psi: PsiDynamicsConfig = field(default_factory=PsiDynamicsConfig)
    compress_ms_per_mb: float = 0.0
    swap_cost_some_per_mb: float = 0.0
    zram_compress: Optional[ZramCompressConfig] = None
    lmkd: Optional[LinkLmkdConfig] = None

    def __post_init__(self) -> None:
        # 与 MemcgGroupConfig / MemcgConfig 同口径：非法配置在构造时就报错（validate_global_link_config 也可单独调用）
        validate_global_link_config(self)

    def compress_ms(self, swapped_kb: int) -> float:
        """整机换出 `swapped_kb` kB 原始匿名页的 zram 压缩 CPU 耗时（ms）：`round(kb × 系数 / 1024, 3)`。

        `swapped_kb <= 0` 或系数为 0 时返回 0.0。
        """
        if swapped_kb <= 0 or self.compress_ms_per_mb <= 0.0:
            return 0.0
        return round(swapped_kb * self.compress_ms_per_mb / 1024.0, 3)

    def swap_cost_some(self, swapped_kb: int) -> float:
        """整机换出 `swapped_kb` kB 原始匿名页叠加到整机 some avg10 的增量（百分点）：`round(kb × 系数 / 1024, 3)`。

        `swapped_kb <= 0` 或系数为 0 时返回 0.0。
        """
        if swapped_kb <= 0 or self.swap_cost_some_per_mb <= 0.0:
            return 0.0
        return round(swapped_kb * self.swap_cost_some_per_mb / 1024.0, 3)


def validate_global_link_config(config: GlobalLinkConfig) -> None:
    if config.min_kb < 0:
        raise ValueError("min_kb 不能为负")
    if config.low_kb < 0:
        raise ValueError("low_kb 不能为负")
    if config.low_kb < config.min_kb:
        raise ValueError("low_kb 不能小于 min_kb")
    if not isinstance(config.protect_low, bool):
        raise ValueError("protect_low 必须是 bool")
    # 用 `not (x >= 0.0)` 同时拦住负数与 NaN（与 PsiBackpressureConfig 同口径）
    if not (config.compress_ms_per_mb >= 0.0):
        raise ValueError("compress_ms_per_mb 不能为负")
    if not (config.swap_cost_some_per_mb >= 0.0):
        raise ValueError("swap_cost_some_per_mb 不能为负")
    # 非线性 zram 压缩配置（7.26）：order 非法 / 五系数为负或 NaN → validate_zram_compress_config 的 ValueError
    if config.zram_compress is not None:
        validate_zram_compress_config(config.zram_compress)
    # LMKD 兜底配置（7.29）：min_adj 范围 / kill_timeout_ms 非负 / kill_heaviest 为 bool
    if config.lmkd is not None:
        validate_link_lmkd_config(config.lmkd)


@dataclass(frozen=True)
class GlobalLinkKill:
    """一次整机 LMKD 兜底击杀的记录（7.29；`MemcgGlobalLink` 在 `free < min_kb` 时跨组挑 victim）。

    - `freed_kb`：本次释放的常驻 anon + file + zram 压缩块（同 `MemcgSimulator._kill` 口径）；
    - `reason`：恒为 `"lmkd_under_min"`（`LMKD_UNDER_MIN_REASON`：整机回收后仍低于 min 水位）。
    """

    ts_ms: int
    group: str
    pid: int
    name: str
    oom_score_adj: int
    freed_kb: int
    reason: str = LMKD_UNDER_MIN_REASON


@dataclass(frozen=True)
class GlobalLinkStep:
    """一次 `MemcgGlobalLink.step()` 的结果：组内结算快照 + 整机水位回收 + 整机 PSI。

    - `action`：本步整机水位判定（`ok / kswapd / direct_reclaim`）；
    - `groups`：各组快照（`MemcgSimulator.step()` 产出，**组内结算后、整机回收前**的时点）；
    - `free_kb / zram_used_kb`：本步结束时宿主空闲与共享 zram 占用（组内结算 + 整机回收都算完）；
    - `reclaimed_file_kb`：本步**整机回收**的文件页 kB（不含组内 high / max 回收）；
    - `swapped_kb`：本步**整机回收**换出的原始匿名页 kB（不含组内 high / max 与组内换入）；
    - `donor_groups`：本步整机回收实际动过的组（按首次被回收的先后：先阶梯一后阶梯二、阶梯内按供体顺序）；
    - `protected_groups`：本步因 `usage <= memory.low` 被整机回收跳过的组（按组配置顺序；`protect_low=False`
      或 `action == ok` 时为空）；
    - `under_min_kb`：整机回收后仍低于整机 min 水位的缺口 kB（0 = 已补到 min 以上）；
    - `sys_psi_some_avg10 / sys_psi_full_avg10`：本步结束的整机 PSI（`/proc/pressure/memory` 口径，含
      `observe(action)` 与本步换出代价 `add_some`）；
    - `compress_ms`：本步**整机回收**换出的 zram 压缩 CPU 耗时（ms，系数 0.0 时恒 0.0）；
    - `swap_cost_some`：本步**整机回收**换出叠加到整机 some avg10 的增量（百分点，系数 0.0 时恒 0.0）。
    - `zram_compress_ms`：本步整机回收换出的**非线性** zram 压缩耗时（ms，7.26；`zram_compress` 未配置或本步
      没换出时恒 0.0），按各组 `compressibility` 的 `compress_ms(kb, c)` 求和后 round 3；
    - `zram_compress_cost_some`：本步非线性压缩耗时折成的 some 增量（百分点，7.26；`= round(zram_compress_ms ×
      some_per_compress_ms, 3)`，> 0.0 时在 `swap_cost_some` 之后经 `sys_psi.add_some` 叠加）。
    - `kills`：本步整机 LMKD 兜底击杀的记录元组（7.29；`link.lmkd` 为 None 或本步补满 / 无需兜底时为空）；
      每条 kill 后整机 PSI 调一次 `relieve()`，所以 `sys_psi_some_avg10 / sys_psi_full_avg10` 是本步全部
      `observe / add_some / relieve` 之后的末态；
    - `blocked_reason`：LMKD 兜底过程中被挡住 / 没候选时的原因（7.29）：`"kill_timeout"`（`kill_timeout_ms`
      冷却挡住下一次 kill）或 `"no_victim"`（没有 `oom_score_adj >= min_adj` 的存活成员）；补满 min 或
      `lmkd=None` 时为 None。
    """

    ts_ms: int
    action: str
    groups: Tuple[MemcgGroupStep, ...]
    free_kb: int
    zram_used_kb: int
    reclaimed_file_kb: int = 0
    swapped_kb: int = 0
    donor_groups: Tuple[str, ...] = ()
    protected_groups: Tuple[str, ...] = ()
    under_min_kb: int = 0
    sys_psi_some_avg10: float = 0.0
    sys_psi_full_avg10: float = 0.0
    compress_ms: float = 0.0
    swap_cost_some: float = 0.0
    zram_compress_ms: float = 0.0
    zram_compress_cost_some: float = 0.0
    kills: Tuple[GlobalLinkKill, ...] = ()
    blocked_reason: Optional[str] = None


class MemcgGlobalLink:
    """`MemcgSimulator`（组内限额）+ 整机水位 / 整机 PSI 的联动层（教学模型）。

    构造参数与 `MemcgSimulator` 相同（`groups / members / config / free_kb`），外加 `link=GlobalLinkConfig`；
    成员对象会被直接改写（与 `MemcgSimulator` 同口径，跨次回放请用工厂新建成员）。
    """

    def __init__(
        self,
        groups: Sequence[MemcgGroupConfig],
        members: Iterable[MemcgMember],
        *,
        config: MemcgConfig | None = None,
        link: GlobalLinkConfig | None = None,
        free_kb: int = 0,
    ) -> None:
        self.link = link or GlobalLinkConfig()
        validate_global_link_config(self.link)
        self.sim = MemcgSimulator(groups, members, config=config, free_kb=free_kb)
        self.sys_psi = PsiDynamics(self.link.psi)
        # 非线性 zram 压缩模型（7.26）：未配置 zram_compress 时为 None（旧行为逐字段不变）
        self._zram: Optional[ZramCompressModel] = (
            ZramCompressModel(self.link.zram_compress)
            if self.link.zram_compress is not None
            else None
        )
        self._global_reclaimed_file_kb = 0
        self._global_swapped_kb = 0
        self._global_compress_ms = 0.0
        self._global_swap_cost_some = 0.0
        self._global_zram_compress_ms = 0.0
        self._global_zram_compress_cost_some = 0.0
        self._global_ok_steps = 0
        self._global_kswapd_steps = 0
        self._global_direct_steps = 0
        self._under_min_steps = 0
        # LMKD 兜底（7.29）：最近一次击杀的 ts_ms 用于 `kill_timeout_ms` 冷却；未配置 link.lmkd 时恒不触发
        self.last_lmkd_kill_ts_ms: Optional[int] = None
        self._lmkd_kills = 0
        self._lmkd_blocked_steps = 0
        self._lmkd_blocked_reason_counts: Dict[str, int] = {}
        self._lmkd_killed_pids: List[int] = []
        self._global_donor_steps: Dict[str, int] = {
            name: 0 for name in self.sim.group_names
        }
        self.history: List[GlobalLinkStep] = []

    # ---------- 查询 ----------
    @property
    def watermarks(self) -> Dict[str, int]:
        """整机水位字典 `{"min": min_kb, "low": low_kb}`（可直接喂 `watermark.reclaim_action`）。"""
        return {"min": self.link.min_kb, "low": self.link.low_kb}

    def group_excess_kb(self, group: str) -> int:
        """该组当前可被整机回收的未保护余量 kB：`max(0, usage_kb − low_kb)`。

        `protect_low=False` 时各组 low 被忽略（视作 0），余量就是 `usage_kb`；未知组 `KeyError`。
        """
        usage = self.sim.usage_kb(group)
        low = self.sim.group_config(group).low_kb if self.link.protect_low else 0
        return max(0, usage - low)

    # ---------- 全局回收 ----------
    def _donor_plan(self) -> Tuple[List[Tuple[str, int]], Tuple[str, ...]]:
        """供体计划：`([(组名, 未保护余量)] 按 (−excess, 组配置顺序), 受保护组名元组)`。"""
        plan: List[Tuple[str, int, int]] = []
        protected: List[str] = []
        for idx, name in enumerate(self.sim.group_names):
            usage = self.sim.usage_kb(name)
            low = self.sim.group_config(name).low_kb if self.link.protect_low else 0
            if usage <= low:
                # 只有设了 memory.low（low_kb > 0）且 usage 不超过它才算「受保护」；空组 / low=0 不算
                if self.link.protect_low and low > 0:
                    protected.append(name)
                continue
            plan.append((name, usage - low, idx))
        plan.sort(key=lambda t: (-t[1], t[2]))
        return [(name, excess) for name, excess, _ in plan], tuple(protected)

    def _global_reclaim(
        self, target_kb: int
    ) -> Tuple[int, int, Dict[str, int], Tuple[str, ...], Tuple[str, ...]]:
        """整机回收：把宿主空闲补到 target_kb（整机 low 水位），返回
        `(文件页 kB, 换出原始页 kB, 每组换出原始页 kB, 动过的组, 受保护组)`。

        阶梯二（匿名页换出）在 `link.zram_compress` 已配置时按组取有效压缩比
        `r_eff = R / (R − c·(R − 1))`（`c = MemcgGroupConfig.compressibility`，`R = compress_ratio`）：
        需求 `x_need = min{x : x − int(x / r_eff) >= gap}`，再 `_swap_out(name, min(excess, x_need), ratio=r_eff)`；
        `zram_compress=None` 时 `r_eff = R`，与旧版逐字段一致。`swapped_by_group[name]` 记本步该组被整机换出的
        原始页 kB（只含 > 0 的组；供体的 `compressibility` 用于后面的非线性耗时折算）。
        """
        base_ratio = self.sim.config.compress_ratio
        plan, protected = self._donor_plan()
        remaining = list(plan)
        reclaimed_file = 0
        swapped = 0
        swapped_by_group: Dict[str, int] = {}
        touched: List[str] = []
        # 阶梯一：文件页（1:1 释放宿主空闲）
        for i, (name, excess) in enumerate(remaining):
            gap = target_kb - self.sim.free_kb
            if gap <= 0:
                break
            if excess <= 0:
                continue
            got = self.sim._reclaim_files(name, min(excess, gap))
            if got > 0:
                reclaimed_file += got
                remaining[i] = (name, excess - got)
                if name not in touched:
                    touched.append(name)
        # 阶梯二：匿名页换出到共享 zram（原始页需求 x_need = 满足 x − int(x / r_eff) >= gap 的最小 x）
        for name, excess in remaining:
            gap = target_kb - self.sim.free_kb
            if gap <= 0:
                break
            if excess <= 0:
                continue
            if self._zram is not None:
                group_c = self.sim.group_config(name).compressibility
                ratio = self._zram.effective_ratio(base_ratio, group_c)
            else:
                ratio = base_ratio
            x_need = math.ceil(gap * ratio / (ratio - 1.0))
            while x_need > 1 and (x_need - 1) - int((x_need - 1) / ratio) >= gap:
                x_need -= 1
            got = self.sim._swap_out(name, min(excess, x_need), ratio=ratio)
            if got > 0:
                swapped += got
                swapped_by_group[name] = swapped_by_group.get(name, 0) + got
                if name not in touched:
                    touched.append(name)
        return reclaimed_file, swapped, swapped_by_group, tuple(touched), protected

    # ---------- LMKD 兜底（7.29） ----------
    def _lmkd_kill_allowed(self, ts_ms: int) -> bool:
        """距上一次 LMKD 击杀是否已过 `kill_timeout_ms` 冷却（首次击杀始终允许；`lmkd=None` 恒 False）。"""
        lmkd = self.link.lmkd
        if lmkd is None:
            return False
        if self.last_lmkd_kill_ts_ms is None:
            return True
        return ts_ms - self.last_lmkd_kill_ts_ms >= lmkd.kill_timeout_ms

    def _pick_lmkd_victim(self) -> Optional[MemcgMember]:
        """跨全部组挑 LMKD victim：存活且 `oom_score_adj >= min_adj`，同 `reclaim_sim` 口径走
        `lmkd.select_victim`（`kill_heaviest=True` 时同分先比 rss 再比 pid，False 时同分取 pid 最小）。
        `memory.low` 只拦整机回收、不拦 LMKD——受保护组里够格的成员同样进候选。"""
        lmkd = self.link.lmkd
        if lmkd is None:
            return None
        table: Dict[int, MemcgMember] = {
            m.pid: m
            for m in self.sim.members
            if not m.killed and m.oom_score_adj >= lmkd.min_adj
        }
        if not table:
            return None
        candidates = [
            {
                "pid": m.pid,
                "name": m.name,
                "oom_score_adj": m.oom_score_adj,
                "rss_kb": m.anon_kb + m.file_kb,
            }
            for m in table.values()
        ]
        chosen = select_victim(candidates, kill_heaviest=lmkd.kill_heaviest)
        if chosen is None:
            return None
        return table[int(chosen["pid"])]

    def _lmkd_fallback(self, ts_ms: int) -> Tuple[Tuple[GlobalLinkKill, ...], Optional[str]]:
        """整机回收之后仍 `sim.free_kb < min_kb` 时的 LMKD 兜底循环：冷却允许 → 挑 victim → `sim._kill`
        （释放量加回宿主空闲、zram 台账同步扣减、成员账本清零）→ 记 `GlobalLinkKill`，直到补满 min 水位或
        冷却挡住（`kill_timeout`）/ 没有够格候选（`no_victim`）。`lmkd=None` 时直接返回 `((), None)`。
        整机 PSI 的 `relieve()` 由调用方按 `len(kills)` 逐次执行（同 `reclaim_sim`）。"""
        lmkd = self.link.lmkd
        if lmkd is None:
            return (), None
        kills: List[GlobalLinkKill] = []
        blocked_reason: Optional[str] = None
        while self.sim.free_kb < self.link.min_kb:
            if not self._lmkd_kill_allowed(ts_ms):
                blocked_reason = "kill_timeout"
                break
            victim = self._pick_lmkd_victim()
            if victim is None:
                blocked_reason = "no_victim"
                break
            freed = self.sim._kill(victim)
            self.last_lmkd_kill_ts_ms = ts_ms
            self._lmkd_kills += 1
            self._lmkd_killed_pids.append(victim.pid)
            kills.append(
                GlobalLinkKill(
                    ts_ms=ts_ms,
                    group=victim.group,
                    pid=victim.pid,
                    name=victim.name,
                    oom_score_adj=victim.oom_score_adj,
                    freed_kb=freed,
                    reason=LMKD_UNDER_MIN_REASON,
                )
            )
        if blocked_reason is not None:
            self._lmkd_blocked_steps += 1
            self._lmkd_blocked_reason_counts[blocked_reason] = (
                self._lmkd_blocked_reason_counts.get(blocked_reason, 0) + 1
            )
        return tuple(kills), blocked_reason

    # ---------- 主流程 ----------
    def step(self, charges: Iterable[MemcgCharge], ts_ms: int) -> GlobalLinkStep:
        """组内结算（charge → 组内换入 → high/max → 组内 OOM）→ 整机水位判定 → 全局回收 → 整机 PSI →
        LMKD 兜底（7.29，`link.lmkd` 配置时）。"""
        group_result = self.sim.step(charges, ts_ms)
        action = reclaim_action(self.sim.free_kb, self.watermarks)
        reclaimed_file = 0
        swapped = 0
        swapped_by_group: Dict[str, int] = {}
        donors: Tuple[str, ...] = ()
        protected: Tuple[str, ...] = ()
        if action != OK:
            (
                reclaimed_file,
                swapped,
                swapped_by_group,
                donors,
                protected,
            ) = self._global_reclaim(self.link.low_kb)
        some, full = self.sys_psi.observe(action)
        compress_ms = self.link.compress_ms(swapped)
        swap_cost_some = self.link.swap_cost_some(swapped)
        if swap_cost_some > 0.0:
            # 整机换出代价：observe 之后叠加到整机 some（不改 full 与连续 direct 计数，系数 0.0 时不调用）
            some = self.sys_psi.add_some(swap_cost_some)
        # 非线性 zram 压缩（7.26）：线性账本之后，按供体组 compressibility 折压缩耗时并叠加 some
        zram_compress_ms = 0.0
        zram_cost_some = 0.0
        if self._zram is not None and swapped > 0:
            zram_compress_ms = round(
                sum(
                    self._zram.compress_ms(
                        kb, self.sim.group_config(name).compressibility
                    )
                    for name, kb in swapped_by_group.items()
                    if kb > 0
                ),
                3,
            )
            zram_cost_some = self._zram.cost_some(zram_compress_ms)
            if zram_cost_some > 0.0:
                some = self.sys_psi.add_some(zram_cost_some)
        # LMKD 兜底（7.29）：整机回收 + 换出代价叠加之后仍 < min，按 reclaim_sim 水位不足路径杀进程补到 min；
        # 每次击杀后整机 PSI relief（some/full × relief_factor、连续 direct 归零），同 reclaim_sim / 组内 OOM
        kills, blocked_reason = self._lmkd_fallback(ts_ms)
        for _kill in kills:
            some, full = self.sys_psi.relieve()
        under_min = max(0, self.link.min_kb - self.sim.free_kb)
        self._global_reclaimed_file_kb += reclaimed_file
        self._global_swapped_kb += swapped
        self._global_compress_ms = round(self._global_compress_ms + compress_ms, 3)
        self._global_swap_cost_some = round(
            self._global_swap_cost_some + swap_cost_some, 3
        )
        self._global_zram_compress_ms = round(
            self._global_zram_compress_ms + zram_compress_ms, 3
        )
        self._global_zram_compress_cost_some = round(
            self._global_zram_compress_cost_some + zram_cost_some, 3
        )
        if action == OK:
            self._global_ok_steps += 1
        elif action == KSWAPD:
            self._global_kswapd_steps += 1
        elif action == DIRECT_RECLAIM:
            self._global_direct_steps += 1
        if under_min > 0:
            self._under_min_steps += 1
        for name in donors:
            self._global_donor_steps[name] += 1
        result = GlobalLinkStep(
            ts_ms=ts_ms,
            action=action,
            groups=group_result.groups,
            free_kb=self.sim.free_kb,
            zram_used_kb=self.sim.zram_used_kb,
            reclaimed_file_kb=reclaimed_file,
            swapped_kb=swapped,
            donor_groups=donors,
            protected_groups=protected,
            under_min_kb=under_min,
            sys_psi_some_avg10=some,
            sys_psi_full_avg10=full,
            compress_ms=compress_ms,
            swap_cost_some=swap_cost_some,
            zram_compress_ms=zram_compress_ms,
            zram_compress_cost_some=zram_cost_some,
            kills=kills,
            blocked_reason=blocked_reason,
        )
        self.history.append(result)
        return result

    def run(
        self, steps: Iterable[Tuple[int, Sequence[MemcgCharge]]]
    ) -> List[GlobalLinkStep]:
        """按 `(ts_ms, charges)` 序列逐步回放，返回每步结果列表。"""
        return [self.step(charges, ts_ms) for ts_ms, charges in steps]

    def summary(self) -> Dict[str, object]:
        """`MemcgSimulator.summary()` + 整机联动累计：`global_reclaimed_file_kb / global_swapped_kb /
        global_ok_steps / global_kswapd_steps / global_direct_steps / global_donor_steps（每组被整机回收动过的步数）/
        under_min_steps / global_min_kb / global_low_kb / protect_low / sys_psi_some_avg10 / sys_psi_full_avg10 /
        sys_psi_peak_some_avg10 / sys_psi_peak_full_avg10 / global_compress_ms / global_swap_cost_some /
        global_compress_ms_per_mb / global_swap_cost_some_per_mb / global_zram_compress_ms /
        global_zram_compress_cost_some`（末两键 7.26：非线性 zram 压缩耗时与 some 增量累计；未配置
        `link.zram_compress` 时恒 0.0）。7.29 再追加 LMKD 兜底四键：`lmkd_kills`（累计击杀成员数）、
        `lmkd_blocked_steps`（补不满 min 且被挡住的步数）、`lmkd_blocked_reason_counts`（原因 → 次数，
        `kill_timeout` / `no_victim`）、`lmkd_killed_pids`（按击杀顺序的 pid 列表）；未配置 `link.lmkd` 时
        恒 0 / 0 / {} / []，且不进 `groups.<组>.killed_pids`（那是组内 OOM 口径）。"""
        out = self.sim.summary()
        out.update(
            {
                "global_reclaimed_file_kb": self._global_reclaimed_file_kb,
                "global_swapped_kb": self._global_swapped_kb,
                "global_ok_steps": self._global_ok_steps,
                "global_kswapd_steps": self._global_kswapd_steps,
                "global_direct_steps": self._global_direct_steps,
                "global_donor_steps": dict(self._global_donor_steps),
                "under_min_steps": self._under_min_steps,
                "global_min_kb": self.link.min_kb,
                "global_low_kb": self.link.low_kb,
                "protect_low": self.link.protect_low,
                "sys_psi_some_avg10": self.sys_psi.some_avg10,
                "sys_psi_full_avg10": self.sys_psi.full_avg10,
                "sys_psi_peak_some_avg10": self.sys_psi.peak_some_avg10,
                "sys_psi_peak_full_avg10": self.sys_psi.peak_full_avg10,
                "global_compress_ms": self._global_compress_ms,
                "global_swap_cost_some": self._global_swap_cost_some,
                "global_compress_ms_per_mb": self.link.compress_ms_per_mb,
                "global_swap_cost_some_per_mb": self.link.swap_cost_some_per_mb,
                "global_zram_compress_ms": self._global_zram_compress_ms,
                "global_zram_compress_cost_some": self._global_zram_compress_cost_some,
                "lmkd_kills": self._lmkd_kills,
                "lmkd_blocked_steps": self._lmkd_blocked_steps,
                "lmkd_blocked_reason_counts": dict(self._lmkd_blocked_reason_counts),
                "lmkd_killed_pids": list(self._lmkd_killed_pids),
            }
        )
        return out
