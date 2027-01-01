"""cgroup v2 内存控制（memcg）的教学模型：`memory.high` 节流、`memory.max` 组内 OOM（含 `memory.oom.group` 整组杀）、按组 PSI 与 zram 换出 / 换入代价。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.2 / 4.5 / 4.6 节；`knowledge/12-end-to-end-reclaim-simulation.md` 第 8 节（差距项）。

`reclaim_sim.py` 建模的是**整机**视角（一个全局 `free_kb` + 所有进程 + zram + LMKD）；
真机上还有另一层——**每个 cgroup 自己的内存限额**（Android 上每个 App 通常落在独立的
`uid_xxx` / `pid_xxx` 内存组里，见 knowledge/04）：

- `memory.high`（软上限）：组的 `memory.current` 超过 high 时，内核在**该组内**回收（先回收该组的
  文件页，再把匿名页换出到 zram），回收带来的 stall 记到**该组自己的 `memory.pressure`**
  （per-cgroup PSI）；回收后仍超过 high 的部分被节流（throttle，分配内存的任务被放慢）；
- `memory.max`（硬上限）：组内回收后仍超过 max，就在**该组内**触发 OOM killer
  （`memory.events` 的 `oom` / `oom_kill`），只杀本组进程、不影响其他组；
- `memory.events`：每组一份计数（`low / high / max / oom / oom_kill / oom_group_kill`），真机上
  `cat .../memory.events` 就能读。本模型输出同名字典，并提供两种文本渲染：
  `memory_events_text()` ↔ `cgroup.parse_memory_events`、`memory_pressure_text()` ↔ `psi.parse_psi`，
  便于把仿真结果与真机采集文本按同一套解析器对账。

本模块**不复刻内核**的 memcg 回收实现，只保留调优 / 面试最关心的性质，并显式写清教学简化：

1. 只有**本步收到非零 charge 的组**才做限额检查（内核也是在 charge 路径上触发 high / max 回收）；
   本步没有 charge 的组只让 per-cgroup PSI 按 ok 步衰减；
2. 组内回收的候选与整机回收同口径：只回收 cached / frozen 成员的页，按 `oom_score_adj` 降序、pid 升序；
   先文件页（直接释放），不够再把匿名页换出到**全机共享**的 zram（上限 `zram_limit_kb`、压缩比
   `compress_ratio`，净释放 `x − int(x / ratio)`，压缩块占 `int(x / ratio)`）；换出的匿名页可在后续步
   经 `swap_in_kb_per_group_per_step` 从 zram 换回物理内存（见第 7 条）；
3. 每次 charge 触发**最多一次**组内 OOM 触发（与 reclaim_sim 一步最多杀一个同口径）：候选为组内存活且
   `oom_score_adj >= kill_adj` 的成员，按 `lmkd.select_victim` 规则选出触发者（`oom_score_adj` 最大，同分
   `kill_heaviest=True` 取 rss 最大、再取 pid 最大）；没有够格候选就只记 `oom`、不杀；
   - `MemcgGroupConfig.oom_group=False`（默认，对应 `memory.oom.group=0`）：只杀触发者一个；
   - `oom_group=True`（对应 `memory.oom.group=1`）：**整组一起杀**——先杀触发者，再把组内其余仍存活且
     `oom_score_adj >= kill_adj` 的成员按 `(-oom_score_adj, pid)` 顺序全部杀掉（一次 OOM 触发只做一次整组判定，
     `oom_group_kill += 1`；触发者记在 `MemcgOomKill`、其余被杀 pid 记在 `group_killed_pids`）；
   被杀释放 `anon_kb + file_kb + zram_kb`（`MemcgOomKill.freed_kb` 是本次 OOM 触发的释放总量）；
4. `memory.events` 计数口径（**本模型按"步"计数**，不是内核内部事件次数）：
   - `high`：本步该组入口 usage 超过 `high_kb` 的次数（触发 memory.high 组内回收）；
   - `max`：本步该组 max 检查时 usage 超过 `max_kb` 的次数；
   - `oom`：本步 max 回收后 usage 仍超过 `max_kb` 的次数（OOM 条件成立，无论是否真的杀到进程）；
   - `oom_kill`：本步确实杀到的**进程数**（单杀 +1；整组杀 N 个 +N，因此 `oom_kills == len(killed_pids)`）；
   - `oom_group_kill`：本步发生整组 OOM 击杀（`oom_group=True` 且确实杀到了进程）的次数；
   - `low`：本模型不产生（恒 0）；
5. per-cgroup PSI 直接复用 `psi_dynamics.PsiDynamics`（每组一个实例）：本步触发过 high 或 max 回收 →
   记一次 direct reclaim（some +`some_gain_direct`，连续 `full_after_consecutive_direct` 步起 full
   开始累加）；本步发生了组内 OOM kill → 在 direct 之后再 `relieve()` 折扣；本步未触发任何限额（含没收到
   charge 但发生了换入的组）→ 记一次 ok 步（指数衰减）。每组每步恰好 observe 一次；本步如果发生了换出且
   `swap_cost_some_per_mb > 0`，换出代价经 `add_some` 叠加到**该组** some；如果发生了换入且
   `swap_in_cost_some_per_mb > 0`，换入代价再经 `add_some` 叠加到该组 some（顺序：observe → 换出代价 →
   换入代价 → `relieve`，与 `reclaim_sim` 的 swap_cost / swap_in 顺序同口径）；
6. 换出代价账本（默认 0.0 = 不计代价，旧行为逐字段不变）：每次组内 `_reclaim`（high / max 两段各自
   结算）换出 `s` kB 原始匿名页时，按 `compress_ms(kb) = round(kb × compress_ms_per_mb / 1024, 3)`
   累计压缩 CPU 耗时 `compress_ms`，按 `swap_cost_some(kb) = round(kb × swap_cost_some_per_mb / 1024, 3)`
   累计 some 增量 `swap_cost_some`；两者都进 `MemcgGroupStep`、`summary()` 每组累计
   （`compress_ms` / `swap_cost_some`）与 `memcg_whatif.flatten_memcg_summary` 的跨组总额；
7. 换入代价账本（zram swap-in，默认 `swap_in_kb_per_group_per_step=0` = 不换入，旧行为逐字段不变）：
   每步在施加 charge 之后、限额检查之前，对**每个组**（按组配置顺序）从本组仍在 zram 里（`zram_kb > 0`）的
   cached / frozen 存活成员换回最多 `swap_in_kb_per_group_per_step` kB 原始匿名页——候选按 `oom_score_adj` 降序、
   pid 升序，每个成员可换回上限 `orig_backed = min(swapped_kb, ceil(zram_kb × compress_ratio))`，换入
   `x = min(剩余预算, orig_backed)` 时释放压缩块 `c = zram_kb`（取完）或 `c = min(zram_kb, int(x / compress_ratio))`
   （截断，与换出 `int(x / ratio)` 对称）：账本 `anon_kb += x`、`swapped_kb −= x`、`zram_kb −= c`、
   `zram_used_kb −= c`、宿主空闲净减 `x − c`（触底钳制为 0），台账不变量不变；本步发生换入的组**视同收到 charge**
   做一次限额检查（内核换入缺页也是 charge），于是「换入 → usage 回升超 high → 又被换出」的组内抖动自然出现。
   换入 `x` kB 按 `swap_in_ms(x) = round(x × swap_in_decompress_ms_per_mb / 1024, 3)` 记解压 CPU 耗时、按
   `swap_in_cost_some(x) = round(x × swap_in_cost_some_per_mb / 1024, 3)` 叠加到该组 some（见第 5 条顺序）；
   三者进 `MemcgGroupStep`（`swap_in_kb / swap_in_ms / swap_in_cost_some`）、`summary()` 每组同名键与
   `memcg_whatif.flatten_memcg_summary` 的跨组总额；
8. 宿主空闲 `free_kb` 只做台账（charge 扣减并触底钳制为 0；组内回收释放 `file + (x − int(x / ratio))`；
   kill 释放常驻页与 zram 压缩块；换入净减 `x − int(x / ratio)` 并释放压缩块），**不建模整机水位 / 全局 kswapd /
   LMKD**——全局回收仍是 `reclaim_sim` 的职责，而「整机水位 + `memory.low` 保护的跨组全局回收 + 整机 PSI」由
   `memcg_global.py` 的 `MemcgGlobalLink` 在本模块之上叠加（见 knowledge/04 4.8 节）；本模块另提供两段组内回收
   原语 `_reclaim_files`（只回收文件页）与 `_swap_out`（只换出匿名页）供该联动层按「文件页 → 匿名页换出」两段
   阶梯跨组调用，`_reclaim` 就是这两段的组合。台账不变量：`free_kb + Σ存活成员(anon_kb + file_kb) + zram_used_kb`
   全程守恒（charge 只是把空闲搬进成员，回收 / 换出 / 换入 / kill 只是搬回去）。
9. `memory.low`（`MemcgGroupConfig.low_kb`，默认 0 = 不保护，与 `memory.low 0` 同口径）：只表示「整机 / 跨组回收
   时对本组的软保护」，**组内 high / max 触发的回收不看它**（与内核口径一致：low 是「别人回收时对我的保护」）；
   本模块只保存该字段（顺带自动进 `memcg_whatif.GROUP_FIELDS` 的 `group.<组名>.low_kb` 轴，在纯组内限额下不改变
   任何指标），真正读取它的是 `memcg_global.MemcgGlobalLink`（组 usage ≤ low 的组在全局回收里被跳过、组最多被
   全局回收 `usage − low_kb`）。
10. 组可压缩页比例 `MemcgGroupConfig.compressibility`（默认 1.0 = 全部可压缩，`(0, 1]`，7.26）：
   由 `zram_compress.validate_compressibility` 校验（非法报 `compressibility 必须在 (0, 1] 内`）。与 `low_kb`
   一样**组内 high / max 触发的回收不看它**（组内 `_reclaim` 仍按 `compress_ratio` 折算），真正读取它的是
   `memcg_global.MemcgGlobalLink` 的整机回收：配置了 `GlobalLinkConfig.zram_compress` 时，整机阶梯二按该组的
   有效压缩比 `r_eff = R / (R − c·(R − 1))` 申请原始页并调用 `_swap_out(..., ratio=r_eff)`（临时覆盖压缩比，
   不改进程级页面归属）；它会自动进 `memcg_whatif.GROUP_FIELDS` 的 `group.<组名>.compressibility` 轴，在纯组内
   限额回放里不改变任何指标。

所有默认值都是教学取值，不是真机标定。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .freezer_model import CACHED, FROZEN, VALID_STATES
from .lmkd import select_victim
from .psi_dynamics import PsiDynamics, PsiDynamicsConfig
from .watermark import DIRECT_RECLAIM, OK
from .zram_compress import validate_compressibility

# 组内回收只动 cached / frozen 成员（与 reclaim_sim.RECLAIMABLE_STATES 同口径）
RECLAIMABLE_STATES: Tuple[str, ...] = (CACHED, FROZEN)

# memory.events 的键（与 cgroup.parse_memory_events 的返回键一致，顺序固定）
MEMCG_EVENT_KEYS: Tuple[str, ...] = (
    "low",
    "high",
    "max",
    "oom",
    "oom_kill",
    "oom_group_kill",
)


@dataclass(frozen=True)
class MemcgGroupConfig:
    """一个 memory cgroup 的限额配置（0 表示该限额未设置）。

    - name：组名（如 `uid_10123` / `top-app`）；
    - high_kb：`memory.high` 软上限（超过 → 组内回收 + 节流，不直接杀）；
    - max_kb：`memory.max` 硬上限（回收后仍超过 → 组内 OOM kill）；
    - oom_group：`memory.oom.group`：True 时本组触发 OOM 会**整组一起杀**（先杀触发者，再把组内其余
      `oom_score_adj >= kill_adj` 的存活成员按 `(-oom_score_adj, pid)` 全部杀掉，`oom_group_kill` 递增）；
      False（默认）只杀触发者一个。必须传 bool（0 / 1 不自动转换）。
    - low_kb：`memory.low` 软保护（kB，默认 0 = 不保护；见模块 docstring 第 9 条）：组 usage ≤ low_kb 时，
      整机 / 跨组回收（`memcg_global.MemcgGlobalLink`）跳过本组；组最多被全局回收 `usage − low_kb`。
      **组内 high / max 触发的回收不看它**；在只有 `MemcgSimulator` 的回放里它不改变任何指标。
      加在字段表末尾（`oom_group` 之后）以保持旧位置参数 `(name, high_kb, max_kb, oom_group)` 兼容。
    - compressibility：组内匿名页的可压缩页比例 c ∈ (0, 1]（默认 1.0 = 全部可压缩，7.26；见模块 docstring
      第 10 条）。**组内 high / max 触发的回收不看它**；只有 `memcg_global.MemcgGlobalLink` 在
      `GlobalLinkConfig.zram_compress` 已设置时才读它（有效压缩比 `R / (R − c·(R − 1))` 与非线性压缩耗时）。
      加在字段表末尾（`low_kb` 之后）以保持旧位置参数 `(name, high_kb, max_kb, oom_group, low_kb)` 兼容。
    """

    name: str
    high_kb: int = 0
    max_kb: int = 0
    oom_group: bool = False
    low_kb: int = 0
    compressibility: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("组名不能为空")
        if self.high_kb < 0:
            raise ValueError("high_kb 不能为负")
        if self.max_kb < 0:
            raise ValueError("max_kb 不能为负")
        if not isinstance(self.oom_group, bool):
            raise ValueError("oom_group 必须是 bool")
        if self.low_kb < 0:
            raise ValueError("low_kb 不能为负")
        # 可压缩页比例 (0, 1]：not (c > 0 and c <= 1) 同时拦住 0、负数、> 1 与 NaN
        validate_compressibility(self.compressibility)


@dataclass
class MemcgMember:
    """组内一个进程的内存账本（轻量版 SimProcess：多一个 group 字段）。"""

    name: str
    pid: int
    group: str
    oom_score_adj: int
    anon_kb: int
    file_kb: int = 0
    state: str = CACHED
    killed: bool = False
    swapped_kb: int = 0  # 当前仍在 zram 中的原始匿名页 kB
    zram_kb: int = 0  # 当前在 zram 中占用的压缩后 kB


@dataclass(frozen=True)
class MemcgConfig:
    """memcg 仿真配置（教学默认值：无 zram、压缩比 2.0、只杀 adj >= 900 的成员）。

    - zram_limit_kb：全机共享 zram 上限（0 = 不可换出匿名页，组内回收只能回收文件页）；
    - compress_ratio：压缩比（原始页 kB / 压缩后 kB，必须 > 1）；
    - psi：per-cgroup PSI 动态模型配置（每个组各持有一份 `PsiDynamics` 实例）；
    - kill_adj：组内 OOM 只杀 `oom_score_adj >= kill_adj` 的成员（默认 900，同 LMKD 缓存类阈值口径）；
    - kill_heaviest：同 adj 时是否优先杀 rss 最大的（透传给 `lmkd.select_victim`）；
    - compress_ms_per_mb：换出代价系数（默认 0.0 = 不计代价）——每换出 1 MB（1024 kB）原始匿名页的
      zram 压缩 CPU 耗时（毫秒），累计到 `MemcgGroupStep.compress_ms` / `summary()` 每组 `compress_ms`；
    - swap_cost_some_per_mb：换出代价系数（默认 0.0 = 不计代价）——每换出 1 MB 额外叠加到**该组**
      `memory.pressure` some avg10 的百分点，经 `PsiDynamics.add_some` 叠加；
    - swap_in_kb_per_group_per_step：**每组每步**最多从本组 zram 换回多少 kB 原始匿名页（默认 0 = 不换入；
      > 0 时每步在 charge 之后、限额检查之前做组内换入，发生换入的组视同收到 charge 做一次限额检查）；
    - swap_in_decompress_ms_per_mb：换入代价系数（默认 0.0 = 不计代价）——每换入 1 MB（1024 kB）原始匿名页的
      zram 解压 CPU 耗时（毫秒），累计到 `MemcgGroupStep.swap_in_ms` / `summary()` 每组 `swap_in_ms`；
    - swap_in_cost_some_per_mb：换入代价系数（默认 0.0 = 不计代价）——每换入 1 MB 额外叠加到**该组**
      `memory.pressure` some avg10 的百分点，经 `PsiDynamics.add_some` 叠加（在换出代价之后、`relieve` 之前）。
    """

    zram_limit_kb: int = 0
    compress_ratio: float = 2.0
    psi: PsiDynamicsConfig = field(default_factory=PsiDynamicsConfig)
    kill_adj: int = 900
    kill_heaviest: bool = True
    compress_ms_per_mb: float = 0.0
    swap_cost_some_per_mb: float = 0.0
    swap_in_kb_per_group_per_step: int = 0
    swap_in_decompress_ms_per_mb: float = 0.0
    swap_in_cost_some_per_mb: float = 0.0

    def __post_init__(self) -> None:
        if self.zram_limit_kb < 0:
            raise ValueError("zram_limit_kb 不能为负")
        # 用 `not (x > 1.0)` 同时拦住 <= 1 与 NaN
        if not (self.compress_ratio > 1.0):
            raise ValueError("compress_ratio 必须 > 1")
        if not (0 <= self.kill_adj <= 1000):
            raise ValueError("kill_adj 必须在 [0, 1000] 之间")
        # 用 `not (x >= 0.0)` 同时拦住负数与 NaN
        if not (self.compress_ms_per_mb >= 0.0):
            raise ValueError("compress_ms_per_mb 不能为负")
        if not (self.swap_cost_some_per_mb >= 0.0):
            raise ValueError("swap_cost_some_per_mb 不能为负")
        if self.swap_in_kb_per_group_per_step < 0:
            raise ValueError("swap_in_kb_per_group_per_step 不能为负")
        if not (self.swap_in_decompress_ms_per_mb >= 0.0):
            raise ValueError("swap_in_decompress_ms_per_mb 不能为负")
        if not (self.swap_in_cost_some_per_mb >= 0.0):
            raise ValueError("swap_in_cost_some_per_mb 不能为负")

    def compress_ms(self, swapped_kb: int) -> float:
        """组内换出 `swapped_kb` kB 原始匿名页的 zram 压缩 CPU 耗时（ms）。

        `swapped_kb <= 0` 或系数为 0 → 0.0；否则 `round(swapped_kb × 系数 / 1024, 3)`。
        """
        if swapped_kb <= 0 or self.compress_ms_per_mb <= 0.0:
            return 0.0
        return round(swapped_kb * self.compress_ms_per_mb / 1024.0, 3)

    def swap_cost_some(self, swapped_kb: int) -> float:
        """组内换出 `swapped_kb` kB 原始匿名页带来的该组 some avg10 额外增量（百分点）。

        `swapped_kb <= 0` 或系数为 0 → 0.0；否则 `round(swapped_kb × 系数 / 1024, 3)`。
        """
        if swapped_kb <= 0 or self.swap_cost_some_per_mb <= 0.0:
            return 0.0
        return round(swapped_kb * self.swap_cost_some_per_mb / 1024.0, 3)

    def swap_in_ms(self, swapped_in_kb: int) -> float:
        """组内换入 `swapped_in_kb` kB 原始匿名页的 zram 解压 CPU 耗时（ms）。

        `swapped_in_kb <= 0` 或系数为 0 → 0.0；否则 `round(swapped_in_kb × 系数 / 1024, 3)`。
        """
        if swapped_in_kb <= 0 or self.swap_in_decompress_ms_per_mb <= 0.0:
            return 0.0
        return round(swapped_in_kb * self.swap_in_decompress_ms_per_mb / 1024.0, 3)

    def swap_in_cost_some(self, swapped_in_kb: int) -> float:
        """组内换入 `swapped_in_kb` kB 原始匿名页带来的该组 some avg10 额外增量（百分点）。

        `swapped_in_kb <= 0` 或系数为 0 → 0.0；否则 `round(swapped_in_kb × 系数 / 1024, 3)`。
        """
        if swapped_in_kb <= 0 or self.swap_in_cost_some_per_mb <= 0.0:
            return 0.0
        return round(swapped_in_kb * self.swap_in_cost_some_per_mb / 1024.0, 3)


@dataclass(frozen=True)
class MemcgCharge:
    """一次内存分配（charge）：把 `anon_kb + file_kb` 记到 `pid` 所在组。

    - `anon_kb` / `file_kb` 不能为负；
    - 两者都为 0 的 charge 视为空操作（不算"本步收到 charge"，不触发限额检查）。
    """

    pid: int
    anon_kb: int = 0
    file_kb: int = 0

    def __post_init__(self) -> None:
        if self.anon_kb < 0:
            raise ValueError("charge.anon_kb 不能为负")
        if self.file_kb < 0:
            raise ValueError("charge.file_kb 不能为负")


@dataclass(frozen=True)
class MemcgOomKill:
    """一次组内 OOM kill 的记录（整组杀时 `pid` 为触发者，`group_killed_pids` 为随后一起被杀的其他成员）。

    `freed_kb` 是本次 OOM 触发释放的常驻 anon + file + zram 压缩块总量（单杀 = 该 victim 的释放量；
    整组杀 = 触发者 + `group_killed_pids` 之和）。
    """

    ts_ms: int
    group: str
    pid: int
    name: str
    oom_score_adj: int
    freed_kb: int  # 释放的常驻 anon + file + zram 压缩块（同 reclaim_sim._kill 口径）
    group_killed_pids: Tuple[int, ...] = ()  # 整组杀时随触发者一起被杀的其他 pid（单杀为空）


@dataclass(frozen=True)
class MemcgGroupStep:
    """某一步结束时单个组的快照。"""

    group: str
    usage_kb: int  # 本步结束时组 usage（Σ存活成员 anon_kb + file_kb）
    high_hit: bool  # 本步入口 usage > high_kb，触发 memory.high 组内回收
    high_throttled: bool  # high 回收后 usage 仍 > high_kb（被节流）
    max_hit: bool  # max 检查时 usage > max_kb（触发 memory.max 组内回收）
    reclaimed_file_kb: int  # 本步该组回收的文件页 kB（high + max 两段合计）
    swapped_kb: int  # 本步该组换出的原始匿名页 kB（high + max 两段合计）
    oom_killed: Optional[MemcgOomKill]
    psi_some_avg10: float  # 本步结束该组 memory.pressure some avg10
    psi_full_avg10: float  # 本步结束该组 memory.pressure full avg10
    compress_ms: float = 0.0  # 本步该组换出压缩 CPU 耗时（ms，按 compress_ms_per_mb 折算）
    swap_cost_some: float = 0.0  # 本步该组换出叠加到 some avg10 的增量（百分点）
    oom_group_kill: bool = False  # 本步该组发生了整组 OOM 击杀（oom_group=True 且确实杀到了）
    swap_in_kb: int = 0  # 本步该组从 zram 换入的原始匿名页 kB（swap_in_kb_per_group_per_step = 0 时恒 0）
    swap_in_ms: float = 0.0  # 本步该组换入解压 CPU 耗时（ms，按 swap_in_decompress_ms_per_mb 折算）
    swap_in_cost_some: float = 0.0  # 本步该组换入叠加到 some avg10 的增量（百分点）


@dataclass(frozen=True)
class MemcgStepResult:
    """一次 `step()` 的结果：各组快照 + 宿主空闲 / zram 台账。"""

    ts_ms: int
    groups: Tuple[MemcgGroupStep, ...]
    free_kb: int
    zram_used_kb: int


class MemcgSimulator:
    """per-cgroup 内存控制仿真器：按步 charge → 各组 memory.high / memory.max 限额检查。"""

    def __init__(
        self,
        groups: Sequence[MemcgGroupConfig],
        members: Iterable[MemcgMember],
        *,
        config: Optional[MemcgConfig] = None,
        free_kb: int = 0,
    ) -> None:
        self.config = config or MemcgConfig()
        if not groups:
            raise ValueError("groups 不能为空")
        if free_kb < 0:
            raise ValueError("free_kb 不能为负")
        self._groups: Dict[str, MemcgGroupConfig] = {}
        for g in groups:
            if g.name in self._groups:
                raise ValueError(f"重复的组名: {g.name!r}")
            self._groups[g.name] = g
        self.members: List[MemcgMember] = []
        seen_pids: set[int] = set()
        for m in members:
            if m.group not in self._groups:
                raise ValueError(
                    f"成员 {m.name!r} 的组 {m.group!r} 未在 groups 中定义"
                )
            if m.pid in seen_pids:
                raise ValueError(f"重复的 pid: {m.pid}")
            if m.anon_kb < 0 or m.file_kb < 0 or m.swapped_kb < 0 or m.zram_kb < 0:
                raise ValueError(f"成员 {m.pid} 的内存账本不能为负")
            if m.state not in VALID_STATES:
                raise ValueError(f"未知的进程状态: {m.state!r}")
            seen_pids.add(m.pid)
            self.members.append(m)
        self.free_kb = free_kb
        self.zram_used_kb = sum(m.zram_kb for m in self.members if not m.killed)
        self.zram_peak_kb = self.zram_used_kb
        self._psi: Dict[str, PsiDynamics] = {
            name: PsiDynamics(self.config.psi) for name in self._groups
        }
        self._events: Dict[str, Dict[str, int]] = {
            name: {key: 0 for key in MEMCG_EVENT_KEYS} for name in self._groups
        }
        self._reclaimed_file_kb: Dict[str, int] = {name: 0 for name in self._groups}
        self._swapped_kb: Dict[str, int] = {name: 0 for name in self._groups}
        self._compress_ms: Dict[str, float] = {name: 0.0 for name in self._groups}
        self._swap_cost_some: Dict[str, float] = {name: 0.0 for name in self._groups}
        self._swap_in_kb: Dict[str, int] = {name: 0 for name in self._groups}
        self._swap_in_ms: Dict[str, float] = {name: 0.0 for name in self._groups}
        self._swap_in_cost_some: Dict[str, float] = {name: 0.0 for name in self._groups}
        self._throttled_steps: Dict[str, int] = {name: 0 for name in self._groups}
        self._peak_usage_kb: Dict[str, int] = {
            name: self.usage_kb(name) for name in self._groups
        }
        self._killed_pids: Dict[str, List[int]] = {name: [] for name in self._groups}
        self.history: List[MemcgStepResult] = []

    # ---------- 查询 ----------
    def _require_group(self, group: str) -> MemcgGroupConfig:
        if group not in self._groups:
            raise KeyError(f"未知的组: {group!r}")
        return self._groups[group]

    @property
    def group_names(self) -> Tuple[str, ...]:
        """组名（按构造时 `groups` 的配置顺序）——供 `memcg_global` 整机联动按组配置顺序扫描。"""
        return tuple(self._groups)

    def group_config(self, group: str) -> MemcgGroupConfig:
        """该组的限额配置（frozen `MemcgGroupConfig`，含 `low_kb`）；未知组 `KeyError`。"""
        return self._require_group(group)

    def usage_kb(self, group: str) -> int:
        """组当前 usage（memory.current 口径）：Σ 存活成员 anon_kb + file_kb（不含已换出页）。"""
        self._require_group(group)
        return sum(
            m.anon_kb + m.file_kb
            for m in self.members
            if not m.killed and m.group == group
        )

    def events(self, group: str) -> Dict[str, int]:
        """该组 memory.events 计数（全键，按 MEMCG_EVENT_KEYS 顺序）。"""
        self._require_group(group)
        return dict(self._events[group])

    def memory_events_text(self, group: str) -> str:
        """把 `events()` 渲染成 `memory.events` 文本（`cgroup.parse_memory_events` 可解析）。"""
        ev = self.events(group)
        return "".join(f"{key} {ev[key]}\n" for key in MEMCG_EVENT_KEYS)

    def group_psi(self, group: str) -> Tuple[float, float]:
        """该组当前的 `(some avg10, full avg10)`（per-cgroup memory.pressure 口径）。"""
        self._require_group(group)
        psi = self._psi[group]
        return psi.some_avg10, psi.full_avg10

    def memory_pressure_text(self, group: str) -> str:
        """把该组 PSI 渲染成 `memory.pressure` 文本（`psi.parse_psi` 可解析）。"""
        some, full = self.group_psi(group)
        return (
            f"some avg10={some:.2f} avg60=0.00 avg300=0.00 total=0\n"
            f"full avg10={full:.2f} avg60=0.00 avg300=0.00 total=0\n"
        )

    # ---------- 组内回收 / OOM ----------
    def _members_of(self, group: str) -> List[MemcgMember]:
        return [m for m in self.members if m.group == group and not m.killed]

    def _reclaim_files(self, group: str, need_kb: int) -> int:
        """只在组内回收**文件页**（阶梯一，1:1 释放宿主空闲），最多 need_kb kB，返回回收的文件页 kB。

        候选为本组存活、`state in RECLAIMABLE_STATES` 且 `file_kb > 0` 的成员，按 `oom_score_adj` 降序、pid 升序；
        回收直接 `file_kb −= take`、`free_kb += take`。`memcg_global.MemcgGlobalLink` 的整机回收阶梯一直接调用它。
        """
        if need_kb <= 0:
            return 0
        need = need_kb
        reclaimed = 0
        file_donors = [
            m
            for m in self._members_of(group)
            if m.state in RECLAIMABLE_STATES and m.file_kb > 0
        ]
        file_donors.sort(key=lambda m: (-m.oom_score_adj, m.pid))
        for m in file_donors:
            if need <= 0:
                break
            take = min(m.file_kb, need)
            m.file_kb -= take
            self.free_kb += take
            reclaimed += take
            need -= take
        return reclaimed

    def _swap_out(self, group: str, need_kb: int, ratio: Optional[float] = None) -> int:
        """只在组内把**匿名页换出到共享 zram**（阶梯二），按 need_kb kB（原始匿名页口径）申请，返回换出的原始页 kB。

        候选为本组存活、`state in RECLAIMABLE_STATES` 且 `anon_kb > 0` 的成员，按 `oom_score_adj` 降序、pid 升序；
        每个成员 `x = min(anon_kb, 剩余 need, int(zram_free × ratio))`、压缩块 `cost = int(x / ratio)`（防御性钳到
        `zram_free`）：`anon_kb −= x`、`swapped_kb += x`、`zram_kb += cost`、`zram_used_kb += cost`（刷新峰值）、
        `free_kb += x − cost`。共享 zram 满（`zram_free <= 0`）即停。`MemcgGlobalLink` 的整机回收阶梯二直接调用它。

        `ratio`（7.26）：本次换出用的压缩比，`None`（默认）= `self.config.compress_ratio`（组内 high / max 回收
        与旧版逐字段一致）；`MemcgGlobalLink` 配置了 `GlobalLinkConfig.zram_compress` 时传该组的有效压缩比
        `r_eff = R / (R − c·(R − 1))`（`c = MemcgGroupConfig.compressibility`），只影响本次换出的压缩块折算，
        不改 `self.config.compress_ratio` 与成员页归属。
        """
        if need_kb <= 0:
            return 0
        ratio = self.config.compress_ratio if ratio is None else ratio
        need = need_kb
        swapped = 0
        anon_donors = [
            m
            for m in self._members_of(group)
            if m.state in RECLAIMABLE_STATES and m.anon_kb > 0
        ]
        anon_donors.sort(key=lambda m: (-m.oom_score_adj, m.pid))
        for m in anon_donors:
            if need <= 0:
                break
            zram_free = self.config.zram_limit_kb - self.zram_used_kb
            if zram_free <= 0:
                break
            orig_capacity = int(zram_free * ratio)
            x = min(m.anon_kb, need, orig_capacity)
            if x <= 0:
                break
            cost = int(x / ratio)
            if cost > zram_free:  # 防御性钳制：按 orig_capacity 推算不会触发
                cost = zram_free
            m.anon_kb -= x
            m.swapped_kb += x
            m.zram_kb += cost
            self.zram_used_kb += cost
            if self.zram_used_kb > self.zram_peak_kb:
                self.zram_peak_kb = self.zram_used_kb
            self.free_kb += x - cost
            swapped += x
            need -= x
        return swapped

    def _reclaim(self, group: str, need_kb: int) -> Tuple[int, int]:
        """在组内回收最多 need_kb kB（文件页优先，再匿名页换出到共享 zram）= `_reclaim_files` + `_swap_out`。

        返回 `(回收的文件页 kB, 换出的原始匿名页 kB)`；回收 / 换出直接从组内成员的账本扣减。
        """
        if need_kb <= 0:
            return 0, 0
        reclaimed_file = self._reclaim_files(group, need_kb)
        swapped = self._swap_out(group, need_kb - reclaimed_file)
        return reclaimed_file, swapped

    def _swap_in(self, group: str, limit_kb: int) -> int:
        """把最多 limit_kb kB 原始匿名页从 zram 换回本组 cached / frozen 成员（swap-in fault），返回换入 kB。

        - 候选为本组存活、`state in RECLAIMABLE_STATES` 且 `zram_kb > 0`（仍在 zram 里有压缩块）的成员，
          按 `oom_score_adj` 降序、pid 升序取（与 `_reclaim` 的 anon 候选 / `reclaim_sim._swap_in` 同口径）；
        - 每个成员当前在 zram 里的原始页估计 `orig_backed = min(swapped_kb, ceil(zram_kb × ratio))`；
          换入 `x = min(剩余预算, orig_backed)` 原始页：取完（`x >= orig_backed`）时释放它全部 `zram_kb`，
          否则释放 `c = min(zram_kb, int(x / ratio))`（与换出的 `int(x / ratio)` 截断对称）；
        - 账本：`anon_kb += x`、`swapped_kb −= x`、`zram_kb −= c`、`zram_used_kb −= c`，
          宿主空闲净减 `x − c`（恢复 x kB 物理页、释放 c kB 压缩块），触底钳制为 0。
        """
        if limit_kb <= 0:
            return 0
        ratio = self.config.compress_ratio
        remaining = limit_kb
        total_orig = 0
        total_comp = 0
        candidates = [
            m
            for m in self._members_of(group)
            if m.state in RECLAIMABLE_STATES and m.zram_kb > 0
        ]
        candidates.sort(key=lambda m: (-m.oom_score_adj, m.pid))
        for m in candidates:
            if remaining <= 0:
                break
            orig_backed = min(m.swapped_kb, math.ceil(m.zram_kb * ratio))
            if orig_backed <= 0:
                continue
            x = min(remaining, orig_backed)
            if x >= orig_backed:
                c = m.zram_kb
            else:
                c = min(m.zram_kb, int(x / ratio))
            m.anon_kb += x
            m.swapped_kb -= x
            m.zram_kb -= c
            self.zram_used_kb -= c
            total_orig += x
            total_comp += c
            remaining -= x
        if total_orig > 0:
            self.free_kb = max(0, self.free_kb - (total_orig - total_comp))
        return total_orig

    def _pick_victim(self, group: str) -> Optional[MemcgMember]:
        """组内 OOM victim：本组存活且 `oom_score_adj >= kill_adj` 的成员按 select_victim 规则选。"""
        table = {
            m.pid: m
            for m in self._members_of(group)
            if m.oom_score_adj >= self.config.kill_adj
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
        chosen = select_victim(candidates, kill_heaviest=self.config.kill_heaviest)
        if chosen is None:
            return None
        return table[chosen["pid"]]

    def _kill(self, victim: MemcgMember) -> int:
        """组内 OOM 杀掉 victim：释放常驻 anon + file + 它占用的 zram 压缩块，返回释放量。"""
        freed = victim.anon_kb + victim.file_kb + victim.zram_kb
        self.free_kb += freed
        self.zram_used_kb -= victim.zram_kb
        victim.anon_kb = 0
        victim.file_kb = 0
        victim.zram_kb = 0
        victim.swapped_kb = 0
        victim.killed = True
        return freed

    # ---------- 主流程 ----------
    def _enforce(
        self, group: str, ts_ms: int, swap_in_kb: int = 0
    ) -> MemcgGroupStep:
        """对本步收到 charge（或发生换入）的组做 memory.high / memory.max 限额检查并推进该组 PSI。

        `swap_in_kb` 为本步 `_swap_in` 已换入该组的原始匿名页 kB（0 = 无换入），只用于换入代价账本与步快照。
        """
        cfg = self._groups[group]
        usage = self.usage_kb(group)
        if usage > self._peak_usage_kb[group]:
            self._peak_usage_kb[group] = usage
        reclaimed_file = 0
        swapped = 0
        compress_ms = 0.0
        swap_cost_some = 0.0
        swap_in_ms = self.config.swap_in_ms(swap_in_kb)
        swap_in_cost_some = self.config.swap_in_cost_some(swap_in_kb)
        high_hit = False
        high_throttled = False
        max_hit = False
        oom_group_kill = False
        killed: Optional[MemcgOomKill] = None
        ev = self._events[group]
        # 1) memory.high：软上限 → 组内回收 + 节流
        if cfg.high_kb > 0 and usage > cfg.high_kb:
            high_hit = True
            ev["high"] += 1
            f, s = self._reclaim(group, usage - cfg.high_kb)
            reclaimed_file += f
            swapped += s
            compress_ms = round(compress_ms + self.config.compress_ms(s), 3)
            swap_cost_some = round(swap_cost_some + self.config.swap_cost_some(s), 3)
            usage = self.usage_kb(group)
            if usage > cfg.high_kb:
                high_throttled = True
                self._throttled_steps[group] += 1
        # 2) memory.max：硬上限 → 组内回收，仍不够 → 组内 OOM
        if cfg.max_kb > 0 and usage > cfg.max_kb:
            max_hit = True
            ev["max"] += 1
            f, s = self._reclaim(group, usage - cfg.max_kb)
            reclaimed_file += f
            swapped += s
            compress_ms = round(compress_ms + self.config.compress_ms(s), 3)
            swap_cost_some = round(swap_cost_some + self.config.swap_cost_some(s), 3)
            usage = self.usage_kb(group)
            if usage > cfg.max_kb:
                ev["oom"] += 1
                victim = self._pick_victim(group)
                if victim is not None:
                    freed = self._kill(victim)
                    ev["oom_kill"] += 1
                    self._killed_pids[group].append(victim.pid)
                    group_pids: List[int] = []
                    if cfg.oom_group:
                        # memory.oom.group=1：整组一起杀——触发者已先杀，再把其余 adj >= kill_adj 的存活成员
                        # 按 (-adj, pid) 顺序全部杀掉；低于门槛的成员受 kill_adj 保护，不参与整组杀
                        others = sorted(
                            (
                                m
                                for m in self._members_of(group)
                                if m.oom_score_adj >= self.config.kill_adj
                            ),
                            key=lambda m: (-m.oom_score_adj, m.pid),
                        )
                        for m in others:
                            freed += self._kill(m)
                            ev["oom_kill"] += 1
                            group_pids.append(m.pid)
                        self._killed_pids[group].extend(group_pids)
                        ev["oom_group_kill"] += 1
                        oom_group_kill = True
                    killed = MemcgOomKill(
                        ts_ms=ts_ms,
                        group=group,
                        pid=victim.pid,
                        name=victim.name,
                        oom_score_adj=victim.oom_score_adj,
                        freed_kb=freed,
                        group_killed_pids=tuple(group_pids),
                    )
                    usage = self.usage_kb(group)
        self._reclaimed_file_kb[group] += reclaimed_file
        self._swapped_kb[group] += swapped
        self._compress_ms[group] = round(self._compress_ms[group] + compress_ms, 3)
        self._swap_cost_some[group] = round(
            self._swap_cost_some[group] + swap_cost_some, 3
        )
        self._swap_in_kb[group] += swap_in_kb
        self._swap_in_ms[group] = round(self._swap_in_ms[group] + swap_in_ms, 3)
        self._swap_in_cost_some[group] = round(
            self._swap_in_cost_some[group] + swap_in_cost_some, 3
        )
        psi = self._psi[group]
        if high_hit or max_hit:
            psi.observe(DIRECT_RECLAIM)
        else:
            psi.observe(OK)
        if swap_cost_some > 0.0:
            psi.add_some(swap_cost_some)
        if swap_in_cost_some > 0.0:
            psi.add_some(swap_in_cost_some)
        if killed is not None:
            psi.relieve()
        return MemcgGroupStep(
            group=group,
            usage_kb=usage,
            high_hit=high_hit,
            high_throttled=high_throttled,
            max_hit=max_hit,
            reclaimed_file_kb=reclaimed_file,
            swapped_kb=swapped,
            oom_killed=killed,
            psi_some_avg10=psi.some_avg10,
            psi_full_avg10=psi.full_avg10,
            compress_ms=compress_ms,
            swap_cost_some=swap_cost_some,
            oom_group_kill=oom_group_kill,
            swap_in_kb=swap_in_kb,
            swap_in_ms=swap_in_ms,
            swap_in_cost_some=swap_in_cost_some,
        )

    def step(self, charges: Iterable[MemcgCharge], ts_ms: int) -> MemcgStepResult:
        """施加本步的 charge 列表（随后按配置做组内换入）并推进一次限额检查；返回本步结果并记入 history。"""
        charged: List[str] = []
        for c in charges:
            member: Optional[MemcgMember] = None
            for m in self.members:
                if m.pid == c.pid:
                    member = m
                    break
            if member is None:
                raise ValueError(f"charge 的 pid {c.pid} 不存在")
            if member.killed:
                raise ValueError(f"进程 {c.pid} 已被杀，不能再 charge")
            kb = c.anon_kb + c.file_kb
            if kb <= 0:
                continue
            member.anon_kb += c.anon_kb
            member.file_kb += c.file_kb
            self.free_kb = max(0, self.free_kb - kb)
            if member.group not in charged:
                charged.append(member.group)
        # 组内换入（zram swap-in）：按组配置顺序，每组最多 swap_in_kb_per_group_per_step kB；
        # 发生换入的组视同收到 charge（内核换入缺页也是 charge）→ 同样进入本步限额检查
        swapped_in: Dict[str, int] = {}
        if self.config.swap_in_kb_per_group_per_step > 0:
            for name in self._groups:
                got = self._swap_in(name, self.config.swap_in_kb_per_group_per_step)
                if got > 0:
                    swapped_in[name] = got
        steps: List[MemcgGroupStep] = []
        for name in self._groups:  # 按组配置顺序输出
            if name in charged or name in swapped_in:
                steps.append(
                    self._enforce(name, ts_ms, swap_in_kb=swapped_in.get(name, 0))
                )
            else:
                psi = self._psi[name]
                psi.observe(OK)
                steps.append(
                    MemcgGroupStep(
                        group=name,
                        usage_kb=self.usage_kb(name),
                        high_hit=False,
                        high_throttled=False,
                        max_hit=False,
                        reclaimed_file_kb=0,
                        swapped_kb=0,
                        oom_killed=None,
                        psi_some_avg10=psi.some_avg10,
                        psi_full_avg10=psi.full_avg10,
                    )
                )
        result = MemcgStepResult(
            ts_ms=ts_ms,
            groups=tuple(steps),
            free_kb=self.free_kb,
            zram_used_kb=self.zram_used_kb,
        )
        self.history.append(result)
        return result

    def run(
        self, steps: Iterable[Tuple[int, Sequence[MemcgCharge]]]
    ) -> List[MemcgStepResult]:
        """按 `(ts_ms, charges)` 序列逐步回放，返回每步结果列表。"""
        results: List[MemcgStepResult] = []
        for ts_ms, charges in steps:
            results.append(self.step(charges, ts_ms))
        return results

    def summary(self) -> Dict[str, object]:
        """汇总：步数、宿主 free / zram 与每组累计（事件、回收量、换出代价 compress_ms / swap_cost_some、换入 swap_in_kb / swap_in_ms / swap_in_cost_some、PSI 峰值、被杀 pid；`oom_group_kills` 为整组 OOM 击杀步数）。"""
        groups: Dict[str, Dict[str, object]] = {}
        for name in self._groups:
            ev = self._events[name]
            psi = self._psi[name]
            groups[name] = {
                "usage_kb": self.usage_kb(name),
                "peak_usage_kb": self._peak_usage_kb[name],
                "high_events": ev["high"],
                "max_events": ev["max"],
                "oom_events": ev["oom"],
                "oom_kills": ev["oom_kill"],
                "oom_group_kills": ev["oom_group_kill"],
                "throttled_steps": self._throttled_steps[name],
                "reclaimed_file_kb": self._reclaimed_file_kb[name],
                "swapped_kb": self._swapped_kb[name],
                "compress_ms": self._compress_ms[name],
                "swap_cost_some": self._swap_cost_some[name],
                "swap_in_kb": self._swap_in_kb[name],
                "swap_in_ms": self._swap_in_ms[name],
                "swap_in_cost_some": self._swap_in_cost_some[name],
                "psi_some_avg10": psi.some_avg10,
                "psi_full_avg10": psi.full_avg10,
                "psi_peak_some_avg10": psi.peak_some_avg10,
                "psi_peak_full_avg10": psi.peak_full_avg10,
                "killed_pids": list(self._killed_pids[name]),
            }
        return {
            "steps": len(self.history),
            "free_kb": self.free_kb,
            "zram_used_kb": self.zram_used_kb,
            "zram_peak_kb": self.zram_peak_kb,
            "groups": groups,
        }
