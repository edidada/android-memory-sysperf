"""LMKD 高级策略模型：PSI 等级滞回（upgrade/downgrade）、thrashing/swap 余量门槛、kill_timeout 冷却、按等级 oom_adj 阈值。

对应知识点：`knowledge/02-lmkd-psi.md` 第 4.3 节。

这是把 lmkd 在 PSI 模式下的高级判定规则简化成可单元测试的**教学模型**，不是源码复刻：

- PSI 阈值换算：`ro.lmk.psi_partial_stall_ms`（默认 70）与 `ro.lmk.psi_complete_stall_ms`
  （默认 700）以“每 1000ms 窗口内的 stall 毫秒数”为单位；`/proc/pressure/memory` 的 avg10 是
  百分比，模型按 `stall_ms = avg10 × 10` 线性换算（avg10 = 7.0 → 70 ms）。
- 压力等级：`full stall >= psi_complete_stall_ms` → CRITICAL；`some stall >= psi_partial_stall_ms`
  → MEDIUM；否则 NONE。（LOW 只会出现在旧版 `lmkd.decide_kill_level` 的阈值模型里。）
- 升级：`critical_upgrade=True` 且压力进入 MEDIUM 时，some stall 达到
  `psi_complete_stall_ms × upgrade_pressure / 100` 可升级为 CRITICAL；
  `upgrade_pressure=100`（默认）等价于要求 some stall 达到 complete 阈值。
- 降级滞回：`downgrade_pressure`（默认 100，即无滞回）——压力回落后，原等级要等压力跌破
  “入口阈值 × downgrade_pressure / 100”才降级；CRITICAL 看 full（或升级用的 some 阈值）。
- thrashing（`LmkdStrategy(thrashing_source=...)` 可选两条口径）：
  - `"pgscan"`（默认，向后兼容）：用 `/proc/vmstat` 的 `pgscan` / `pgsteal` **累计值差值**计算
    `thrashing_pct = 100 × (scan - steal) / max(steal, 1)`（未回收页相对已回收页的比例，越大越差；
    阈值 100 表示“未回收 : 已回收 = 1 : 1（回收率 50%）”才判抖动）；
  - `"refault"`（AOSP `lmkd.cpp` 窗口口径）：用 `refault.WorkingsetThrashTracker` 按
    `MemorySample.workingset_refault_pages / file_cache_pages` 计算窗口 thrashing 百分比
    （`thrashing = (refault − init) × 100 // (base_file_lru + 1) + prev_thrash_growth`），
    kill 后 `reset_after_kill` 重设窗口基线；此时 `pgscan/pgsteal` 不参与抖动计算。
  有效阈值 `thrashing_limit`
  会变化：等级 NONE（压力解除）时每轮向下衰减 `thrashing_limit × thrashing_limit_decay / 100`，
  地板为同一衰减步长；抖动命中（MEDIUM 及以上）时按同一大步长向上回到基线 `thrashing_limit`。
- swap 余量：`swap_free_pct = 100 × swap_free_kb / swap_total_kb`，低于
  `swap_free_low_percentage`（默认 10）记为 `swap_low`；设备没有 swap（`swap_total_kb == 0`）时
  `swap_free_pct` 记 100.0、`swap_low` 记 False。
- 杀进程门槛（按顺序）：
  1. 等级 NONE → 不杀（`no_pressure`）；
  2. 等级低于 CRITICAL 且“既不抖动、swap 也不紧张” → 不杀（`reclaim_effective`，先靠内核回收/换出）；
  3. 距上次 kill 不足 `kill_timeout_ms` → 不杀（`kill_timeout`，冷却中）；
  4. 按等级取最小 `oom_score_adj`（MEDIUM → `medium_adj` 默认 800；CRITICAL → `critical_adj` 默认 0），
     在阈值以上的进程里复用 `lmkd.select_victim` 选 victim；没有候选 → `no_victim`；
  5. 否则 kill（`killed`，记录 `last_kill_ms` 并累计 `kill_count`）。
  CRITICAL 不再看 thrashing / swap 门槛：complete stall 意味着系统已经卡死，等内核回收来不及。

已知简化（与真实 `lmkd.cpp` 的差距）：
- avg10→ms 是线性近似而非真实的内核窗口统计；thrashing 公式是方向性近似（真实 lmkd 的
  `thrashing_limit` 按 workingset refault 占 file-backed pagecache 的比例算，本模型用
  pgscan/pgsteal 近似）；
- `use_minfree_levels` 只切到旧的比例阈值口径（复用 `lmkd.decide_kill_level`：可用内存
  10%/5%/2% + some 10/40/70，能到 LOW 等级），不是真机读 `lowmemorykiller.minfree/adj`
  数组的实现，也没有等级滞回；
- `direct_reclaim_threshold_ms` 用调用方给的 `direct_reclaim_ms`（本窗口卡在 direct reclaim
  的时长）做近似判定：只绕过 MEDIUM 的 `reclaim_effective` 门槛，不改变等级；
- `lowmem_min_oom_score` 的“内存极低”按 `MemAvailable ≤ 总内存 2%` 判定（教学常量，与旧
  `decide_kill_level` 的 `critical_ratio` 同口径）；`pressure_after_kill_min_score` 只作用于
  kill 之后的紧邻一轮 poll，不看那一轮实际释放了多少内存；
- `swap_compression_ratio` 只折算“可换出的原始数据量 = 剩余逻辑 swap × 压缩比”（0 = 按 README
  语义假设配置的 swap 可全量利用），不模拟 zram 物理内存占用与压缩 CPU 开销；
- 工作集 refault（`workingset_refault`）：`LmkdStrategy(thrashing_source="refault")` 已把
  `refault.py`（`WorkingsetThrashTracker`，lmkd.cpp 窗口口径）回接成 thrashing 门槛输入
  （读取 `MemorySample.workingset_refault_pages / file_cache_pages`，kill 后窗口重设）；
  默认 `thrashing_source="pgscan"` 仍保留 `pgscan/pgsteal` 近似以兼容既有模型与用例。
  两条口径的差异与切换走查见 knowledge/02 4.6 节与 knowledge/12 7.7 节。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, Optional

from .lmkd import (
    CRITICAL,
    LEVEL_NAMES,
    LOW,
    MEDIUM,
    NONE,
    decide_kill_level,
    select_victim,
)
from .refault import RefaultConfig, WorkingsetThrashTracker, validate_refault_config

# avg10 的 1 个百分点（1.00）对应每 1000ms 窗口内 10ms 的 stall
MS_PER_AVG10_UNIT = 10.0

# oom_score_adj 的最大合法值（1001 是 lmkd 的“禁用/不可达”约定值，如 ro.lmk.low / lowmem_min_oom_score）
MAX_OOM_SCORE_ADJ = 1000

# “内存极低”判定：MemAvailable ≤ 总内存的 2%（与 lmkd.decide_kill_level 的 critical_ratio=0.02 同口径）
LOWMEM_AVAILABLE_MAX_PCT = 2.0

# 判定原因（LmkdReclaimDecision.reason）
REASON_KILLED = "killed"
REASON_NO_VICTIM = "no_victim"
REASON_NO_PRESSURE = "no_pressure"
REASON_RECLAIM_EFFECTIVE = "reclaim_effective"
REASON_KILL_TIMEOUT = "kill_timeout"

# thrashing 口径：pgscan/pgsteal 增量比（默认）或 workingset refault 窗口口径（lmkd.cpp）
THRASHING_SOURCE_PGSCAN = "pgscan"
THRASHING_SOURCE_REFAULT = "refault"
THRASHING_SOURCES = (THRASHING_SOURCE_PGSCAN, THRASHING_SOURCE_REFAULT)


def avg10_to_stall_ms(avg10: float) -> float:
    """把 PSI avg10（百分比）换算成“每 1000ms 窗口的 stall 毫秒数”。"""
    return avg10 * MS_PER_AVG10_UNIT


@dataclass(frozen=True)
class LmkdConfig:
    """lmkd 高级策略参数（默认值参考 lmkd README 与 knowledge/02 属性表，均为教学默认值）。

    - psi_partial_stall_ms / psi_complete_stall_ms：MEDIUM / CRITICAL 的 PSI 入口阈值（毫秒 stall）；
    - critical_upgrade：是否允许在 MEDIUM 压力下用 some 压力升级到 CRITICAL（ro.lmk.critical_upgrade）；
    - upgrade_pressure：升级阈值占 complete 阈值的百分比（100 = 需要 some 达到 complete 阈值）；
    - downgrade_pressure：降级滞回比例（100 = 无滞回，跌破入口阈值立即降级）；
    - swap_free_low_percentage：swap 余量低于此百分比视为 swap 紧张；
    - thrashing_limit / thrashing_limit_decay：抖动阈值基线与衰减步长（占基线的百分比）；
    - kill_timeout_ms：两次 kill 的最小间隔（冷却）；
    - medium_adj / critical_adj：MEDIUM / CRITICAL 等级允许被杀的最小 oom_score_adj；
    - kill_heaviest_task：同分时是否优先杀 RSS 最大的（对应 ro.lmk.kill_heaviest_task）；
    - low_adj：LOW 等级允许被杀的最小 oom_score_adj（ro.lmk.low，默认 1001 = 禁用：adj 最大只有 1000）；
    - use_minfree_levels：切到旧的水位/比例阈值定级（ro.lmk.use_minfree_levels），等级可能取到 LOW；
    - direct_reclaim_threshold_ms：卡在 direct reclaim 多久算“卡死”（>0 启用；卡死时绕过 MEDIUM 的
      reclaim_effective 门槛）；
    - pressure_after_kill_min_score：kill 之后紧邻一轮 poll 的候选门槛下限（>0 启用，防止内存还没
      缓过来就接着杀更低 adj 的关键进程）；
    - swap_compression_ratio：估算“可换出的原始数据量 = 剩余逻辑 swap × 压缩比”的比例（默认 1 =
      无压缩；0 = 忽略剩余余量、按配置的 swap 全量可用）；
    - lowmem_min_oom_score：内存极低（MemAvailable ≤ 总内存 2%）时的兜底门槛：不看等级直接杀
      oom_score_adj ≥ max(critical_adj, 该值) 的进程（1001 = 禁用该兜底；合法范围 [201, 1001]）。
    """

    psi_partial_stall_ms: float = 70.0
    psi_complete_stall_ms: float = 700.0
    critical_upgrade: bool = False
    upgrade_pressure: float = 100.0
    downgrade_pressure: float = 100.0
    swap_free_low_percentage: float = 10.0
    thrashing_limit: float = 100.0
    thrashing_limit_decay: float = 10.0
    kill_timeout_ms: int = 100
    medium_adj: int = 800
    critical_adj: int = 0
    kill_heaviest_task: bool = False
    low_adj: int = 1001
    use_minfree_levels: bool = False
    direct_reclaim_threshold_ms: int = 0
    pressure_after_kill_min_score: int = 0
    swap_compression_ratio: float = 1.0
    lowmem_min_oom_score: int = 701

    def __post_init__(self) -> None:
        if self.psi_partial_stall_ms <= 0:
            raise ValueError("psi_partial_stall_ms 必须 > 0")
        if self.psi_complete_stall_ms <= 0:
            raise ValueError("psi_complete_stall_ms 必须 > 0")
        if self.psi_complete_stall_ms < self.psi_partial_stall_ms:
            raise ValueError("psi_complete_stall_ms 不能小于 psi_partial_stall_ms")
        if not (0 < self.upgrade_pressure <= 100):
            raise ValueError("upgrade_pressure 必须在 (0, 100] 内")
        if not (0 < self.downgrade_pressure <= 100):
            raise ValueError("downgrade_pressure 必须在 (0, 100] 内")
        if not (0 <= self.swap_free_low_percentage <= 100):
            raise ValueError("swap_free_low_percentage 必须在 [0, 100] 内")
        if self.thrashing_limit <= 0:
            raise ValueError("thrashing_limit 必须 > 0")
        if not (0 < self.thrashing_limit_decay <= 100):
            raise ValueError("thrashing_limit_decay 必须在 (0, 100] 内")
        if self.kill_timeout_ms < 0:
            raise ValueError("kill_timeout_ms 必须 >= 0")
        if self.critical_adj < 0:
            raise ValueError("critical_adj 必须 >= 0")
        if self.medium_adj <= self.critical_adj:
            raise ValueError("medium_adj 必须大于 critical_adj")
        if not (self.medium_adj <= self.low_adj <= 1001):
            raise ValueError("low_adj 必须在 [medium_adj, 1001] 内")
        if self.direct_reclaim_threshold_ms < 0:
            raise ValueError("direct_reclaim_threshold_ms 必须 >= 0")
        if not (0 <= self.pressure_after_kill_min_score <= 1001):
            raise ValueError("pressure_after_kill_min_score 必须在 [0, 1001] 内")
        if self.swap_compression_ratio < 0:
            raise ValueError("swap_compression_ratio 必须 >= 0（0 = 忽略余量、按配置的 swap 全量可用）")
        if not (201 <= self.lowmem_min_oom_score <= 1001):
            raise ValueError("lowmem_min_oom_score 必须在 [201, 1001] 内")

    @classmethod
    def for_low_ram(cls) -> "LmkdConfig":
        """低内存设备预设：partial stall 200ms、thrashing_limit 30、decay 50（见 knowledge/02 属性表）。"""
        return cls(
            psi_partial_stall_ms=200.0,
            thrashing_limit=30.0,
            thrashing_limit_decay=50.0,
        )

    @property
    def thrashing_decay_step(self) -> float:
        """每轮抖动阈值的调整步长（= 基线 × decay%），同时也是衰减地板。"""
        return self.thrashing_limit * self.thrashing_limit_decay / 100.0


@dataclass(frozen=True)
class MemorySample:
    """一次轮询的输入：PSI avg10 + swap 余量 + `/proc/vmstat` 的累计 pgscan / pgsteal。

    后几个字段是可选的内存/回收状态（默认 0 = 调用方没提供，相关特性不触发）：
    - `mem_available_kb` / `mem_total_kb`：`/proc/meminfo` 的 MemAvailable 与 MemTotal（kB），
      用于 `use_minfree_levels=True` 的等级判定与 `lowmem_min_oom_score` 的内存极低兜底；
    - `direct_reclaim_ms`：本窗口进程卡在 direct reclaim 的时长（毫秒），与
      `direct_reclaim_threshold_ms` 比较判断是否“卡死”；
    - `workingset_refault_pages` / `file_cache_pages`：`/proc/vmstat` 的 workingset_refault
      累计页数与当前 file-backed pagecache 页数（`nr_active_file + nr_inactive_file` 的近似），
      仅在 `LmkdStrategy(thrashing_source="refault")` 时用于窗口口径 thrashing。
    """

    now_ms: int
    psi_some_avg10: float = 0.0
    psi_full_avg10: float = 0.0
    swap_total_kb: int = 0
    swap_free_kb: int = 0
    pgscan: int = 0
    pgsteal: int = 0
    mem_available_kb: int = 0
    mem_total_kb: int = 0
    direct_reclaim_ms: float = 0.0
    workingset_refault_pages: int = 0
    file_cache_pages: int = 0


@dataclass(frozen=True)
class LmkdReclaimDecision:
    """一次 `decide()` 的判定结果。

    - `kill_allowed`：门槛全部通过（`reason` 为 `killed` 或 `no_victim`）；
    - `thrashing_limit`：**本轮判定时使用的**有效阈值（本轮结束后的衰减/回升值见
      `strategy.thrashing_limit`，供下一轮使用）；
    - `cooldown_remaining_ms`：本轮 kill 后为 0；被冷却拦住时为剩余冷却毫秒数；
    - `swappable_kb`：本轮按 `swap_compression_ratio` 折算出的“可换出的原始数据量”（kB，无 swap 时为 0）；
    - `direct_reclaim_stuck`：本轮是否判定“卡在 direct reclaim”（`direct_reclaim_ms ≥ direct_reclaim_threshold_ms > 0`）；
    - `lowmem`：本轮是否命中“内存极低”兜底（MemAvailable ≤ 总内存 2% 且 `lowmem_min_oom_score ≤ 1000`）；
    - `pressure_after_kill`：本轮是否处于 kill 后的保护周期（按 `pressure_after_kill_min_score` 抬高了 `min_adj`）；
    - `thrashing_source`：本轮 thrashing 的口径（`"pgscan"` 或 `"refault"`）。
    """

    level: int
    level_name: str
    kill_allowed: bool
    reason: str
    victim: Optional[Dict] = None
    min_adj: int = 0
    psi_some_stall_ms: float = 0.0
    psi_full_stall_ms: float = 0.0
    thrashing_pct: float = 0.0
    thrashing_limit: float = 0.0
    thrashing: bool = False
    swap_free_pct: float = 100.0
    swap_low: bool = False
    cooldown_remaining_ms: int = 0
    swappable_kb: int = 0
    direct_reclaim_stuck: bool = False
    lowmem: bool = False
    pressure_after_kill: bool = False
    thrashing_source: str = THRASHING_SOURCE_PGSCAN


class LmkdStrategy:
    """lmkd 高级策略的状态机：每次 `decide(sample, processes)` 推进一轮。

    `thrashing_source` 选择 thrashing 口径：
    - `"pgscan"`（默认）：`pgscan/pgsteal` 增量比；
    - `"refault"`：AOSP lmkd.cpp 的 workingset refault 窗口口径，窗口配置来自 `refault`
      （默认 `RefaultConfig()`）；也可通过 `tracker` 传入现成的 `WorkingsetThrashTracker`
      （`reclaim_sim` 与诊断口径共享同一个 tracker）。
    """

    def __init__(
        self,
        config: Optional[LmkdConfig] = None,
        *,
        thrashing_source: str = THRASHING_SOURCE_PGSCAN,
        refault: Optional[RefaultConfig] = None,
        tracker: Optional[WorkingsetThrashTracker] = None,
    ) -> None:
        if thrashing_source not in THRASHING_SOURCES:
            raise ValueError(
                "thrashing_source 必须是 'pgscan' 或 'refault' 之一，"
                f"收到 {thrashing_source!r}"
            )
        self.config = config or LmkdConfig()
        self.thrashing_source = thrashing_source
        self.refault_tracker: Optional[WorkingsetThrashTracker] = None
        if thrashing_source == THRASHING_SOURCE_REFAULT:
            if tracker is not None and refault is not None:
                raise ValueError("tracker 与 refault 不能同时传入（tracker 已携带窗口配置）")
            if tracker is None:
                refault_cfg = refault if refault is not None else RefaultConfig()
                validate_refault_config(refault_cfg)
                tracker = WorkingsetThrashTracker(refault_cfg)
            self.refault_tracker = tracker
        elif tracker is not None or refault is not None:
            raise ValueError("refault / tracker 仅在 thrashing_source='refault' 时可用")
        self.level = NONE
        self.thrashing_limit = float(self.config.thrashing_limit)
        self.thrashing_pct = 0.0
        self.thrashing = False
        self.swap_free_pct = 100.0
        self.swap_low = False
        self.swappable_kb = 0
        self.last_kill_ms: Optional[int] = None
        self.kill_count = 0
        self._last_pgscan: Optional[int] = None
        self._last_pgsteal: Optional[int] = None
        # 上一轮 poll 是否以 kill 结束（用于 pressure_after_kill_min_score 的“kill 后一轮”保护）
        self._after_kill_cycle = False

    # ---------- 查询 ----------
    def min_adj_for_level(self, level: Optional[int] = None) -> int:
        """某等级允许被杀的最小 oom_score_adj（CRITICAL → critical_adj，LOW → low_adj，其余 → medium_adj）。"""
        lvl = self.level if level is None else level
        if lvl >= CRITICAL:
            return self.config.critical_adj
        if lvl == LOW:
            return self.config.low_adj
        return self.config.medium_adj

    def cooldown_remaining_ms(self, now_ms: int) -> int:
        if self.last_kill_ms is None:
            return 0
        return max(0, self.config.kill_timeout_ms - (now_ms - self.last_kill_ms))

    # ---------- 内部状态更新 ----------
    def _validate_sample(self, s: MemorySample) -> None:
        if not (0.0 <= s.psi_some_avg10 <= 100.0):
            raise ValueError("psi_some_avg10 必须在 [0, 100] 内")
        if not (0.0 <= s.psi_full_avg10 <= 100.0):
            raise ValueError("psi_full_avg10 必须在 [0, 100] 内")
        if s.swap_total_kb < 0 or s.swap_free_kb < 0:
            raise ValueError("swap_total_kb / swap_free_kb 不能为负")
        if s.swap_total_kb > 0 and s.swap_free_kb > s.swap_total_kb:
            raise ValueError("swap_free_kb 不能大于 swap_total_kb")
        if s.pgscan < 0 or s.pgsteal < 0:
            raise ValueError("pgscan / pgsteal 不能为负")
        if s.mem_total_kb < 0 or s.mem_available_kb < 0:
            raise ValueError("mem_total_kb / mem_available_kb 不能为负")
        if s.mem_total_kb > 0 and s.mem_available_kb > s.mem_total_kb:
            raise ValueError("mem_available_kb 不能大于 mem_total_kb")
        if s.direct_reclaim_ms < 0:
            raise ValueError("direct_reclaim_ms 不能为负")
        if s.workingset_refault_pages < 0 or s.file_cache_pages < 0:
            raise ValueError("workingset_refault_pages / file_cache_pages 不能为负")

    def _update_thrashing(self, s: MemorySample) -> float:
        """更新抖动比例；返回本轮判定用的有效阈值。

        - `thrashing_source == "pgscan"`：用 pgscan/pgsteal 的累计差值计算；
        - `thrashing_source == "refault"`：用 `WorkingsetThrashTracker.observe()` 按
          `s.now_ms / s.workingset_refault_pages / s.file_cache_pages` 计算窗口口径百分比
          （`pgscan/pgsteal` 不参与）；返回值同样是本轮判定用的有效阈值。
        """
        limit_used = self.thrashing_limit
        if self.thrashing_source == THRASHING_SOURCE_REFAULT:
            assert self.refault_tracker is not None
            pct = self.refault_tracker.observe(
                s.now_ms,
                s.workingset_refault_pages,
                s.file_cache_pages,
                limit_used,
            )
            self.thrashing_pct = float(pct)
            self.thrashing = self.thrashing_pct > limit_used
            return limit_used
        if self._last_pgscan is None or self._last_pgsteal is None:
            scan_d = steal_d = 0
        else:
            scan_d = s.pgscan - self._last_pgscan
            steal_d = s.pgsteal - self._last_pgsteal
            if scan_d < 0 or steal_d < 0:
                # 计数器回绕或设备重启：本轮按无增量处理
                scan_d = steal_d = 0
        self._last_pgscan = s.pgscan
        self._last_pgsteal = s.pgsteal
        if scan_d <= 0:
            self.thrashing_pct = 0.0
        else:
            reclaimed = min(steal_d, scan_d)
            unreclaimed = scan_d - reclaimed
            self.thrashing_pct = round(100.0 * unreclaimed / max(reclaimed, 1), 3)
        self.thrashing = self.thrashing_pct > limit_used
        return limit_used

    def _update_swap(self, s: MemorySample) -> None:
        """更新 swap 余量与是否“swap 紧张”。

        `swap_free_pct` 仍是原始余量百分比（100 × free / total）；`swap_low` 按**可换出的原始数据量**
        判定：`swappable_kb = 剩余逻辑 swap × swap_compression_ratio`（压缩比 2 表示同样的剩余 swap
        能装 2 倍原始数据，更不容易判紧张）；`swap_compression_ratio == 0` 按 README 语义“忽略可用
        内存、假设配置的 swap 可被完全利用”→ `swappable_kb = swap_total_kb`，永不判紧张。
        """
        if s.swap_total_kb > 0:
            self.swap_free_pct = round(100.0 * s.swap_free_kb / s.swap_total_kb, 3)
            ratio = self.config.swap_compression_ratio
            if ratio == 0:
                self.swappable_kb = s.swap_total_kb
            else:
                self.swappable_kb = int(s.swap_free_kb * ratio)
            self.swap_low = (
                self.swappable_kb
                < s.swap_total_kb * self.config.swap_free_low_percentage / 100.0
            )
        else:
            self.swap_free_pct = 100.0
            self.swap_low = False
            self.swappable_kb = 0

    def _select_victim_by_adj(self, processes: Iterable[Dict], min_adj: int) -> Optional[Dict]:
        """在 `oom_score_adj >= min_adj` 的进程里复用 `lmkd.select_victim` 选 victim。"""
        candidates = [
            p
            for p in processes
            if p.get("oom_score_adj") is not None and p["oom_score_adj"] >= min_adj
        ]
        return select_victim(candidates, kill_heaviest=self.config.kill_heaviest_task)

    def _next_level(self, some_ms: float, full_ms: float) -> int:
        """按入口阈值 + 降级滞回计算本轮压力等级。"""
        c = self.config
        g = c.downgrade_pressure / 100.0
        t_med = c.psi_partial_stall_ms
        t_crit = c.psi_complete_stall_ms
        t_up = t_crit * c.upgrade_pressure / 100.0

        if full_ms >= t_crit or (c.critical_upgrade and some_ms >= t_up):
            enter = CRITICAL
        elif some_ms >= t_med:
            enter = MEDIUM
        else:
            enter = NONE

        prev = self.level
        if enter >= prev:
            return enter
        # 压力回落：原等级在滞回区内保持
        if prev == CRITICAL:
            if full_ms >= t_crit * g or (c.critical_upgrade and some_ms >= t_up * g):
                return CRITICAL
        if prev == MEDIUM and some_ms >= t_med * g:
            return MEDIUM
        return enter

    def _apply_limit_decay(self) -> None:
        """按本轮等级/抖动结果调整下一轮的有效抖动阈值。"""
        step = self.config.thrashing_decay_step
        floor = step
        base = float(self.config.thrashing_limit)
        if self.level == NONE:
            self.thrashing_limit = round(max(floor, self.thrashing_limit - step), 3)
        elif self.thrashing:
            self.thrashing_limit = round(min(base, self.thrashing_limit + step), 3)

    # ---------- 主入口 ----------
    def decide(
        self, sample: MemorySample, processes: Iterable[Dict] = ()
    ) -> LmkdReclaimDecision:
        """推进一轮 lmkd 判定：更新状态并（在门槛全部通过且有候选时）选出一个 victim。"""
        self._validate_sample(sample)
        c = self.config
        some_ms = avg10_to_stall_ms(sample.psi_some_avg10)
        full_ms = avg10_to_stall_ms(sample.psi_full_avg10)

        limit_used = self._update_thrashing(sample)
        self._update_swap(sample)
        if c.use_minfree_levels:
            if sample.mem_total_kb <= 0:
                raise ValueError("use_minfree_levels=True 需要 MemorySample.mem_total_kb > 0")
            # 水位/比例模式：复用旧阈值口径（可用内存 10%/5%/2% + some 10/40/70），可能给出 LOW
            self.level = decide_kill_level(
                sample.mem_available_kb,
                sample.mem_total_kb,
                sample.psi_some_avg10,
                psi_full_avg10=sample.psi_full_avg10,
            )
        else:
            self.level = self._next_level(some_ms, full_ms)
        cooldown = self.cooldown_remaining_ms(sample.now_ms)

        # direct reclaim 卡死：阈值 > 0 且本轮卡顿时长达到阈值（只绕过 MEDIUM 的 reclaim_effective 门槛）
        direct_stuck = (
            c.direct_reclaim_threshold_ms > 0
            and sample.direct_reclaim_ms >= c.direct_reclaim_threshold_ms
        )
        # 内存极低兜底：可用内存 ≤ 总内存 2%，且 lowmem_min_oom_score 未设成 1001（禁用）
        lowmem = (
            c.lowmem_min_oom_score <= MAX_OOM_SCORE_ADJ
            and sample.mem_total_kb > 0
            and sample.mem_available_kb * 100 <= sample.mem_total_kb * LOWMEM_AVAILABLE_MAX_PCT
        )
        # kill 后保护周期：仅上一轮 poll 以 kill 结束，且配置了 pressure_after_kill_min_score > 0
        after_kill_guard = self._after_kill_cycle and c.pressure_after_kill_min_score > 0

        if lowmem:
            # 兜底分支不看等级阈值（等级阈值可能是 NONE 的占位值 medium_adj），直接用 lowmem 门槛
            min_adj = max(c.critical_adj, c.lowmem_min_oom_score)
        else:
            min_adj = self.min_adj_for_level()
        if after_kill_guard:
            min_adj = max(min_adj, c.pressure_after_kill_min_score)

        victim: Optional[Dict] = None
        kill_allowed = False
        killed = False
        if lowmem:
            # 内存极低：不看等级，也不看抖动/swap 门槛（内存已经没了，等回收来不及）
            if cooldown > 0:
                reason = REASON_KILL_TIMEOUT
            else:
                kill_allowed = True
                victim = self._select_victim_by_adj(processes, min_adj)
                reason = REASON_NO_VICTIM if victim is None else REASON_KILLED
        elif self.level == NONE:
            reason = REASON_NO_PRESSURE
        elif self.level < CRITICAL and not (
            self.thrashing or self.swap_low or direct_stuck
        ):
            reason = REASON_RECLAIM_EFFECTIVE
        elif cooldown > 0:
            reason = REASON_KILL_TIMEOUT
        else:
            kill_allowed = True
            victim = self._select_victim_by_adj(processes, min_adj)
            reason = REASON_NO_VICTIM if victim is None else REASON_KILLED

        if reason == REASON_KILLED:
            self.last_kill_ms = sample.now_ms
            self.kill_count += 1
            cooldown = 0
            killed = True
            if self.refault_tracker is not None:
                # 与 lmkd.cpp 一致：击杀进程后重设 refault 窗口基线并清零 prev_thrash_growth
                self.refault_tracker.reset_after_kill(
                    sample.now_ms,
                    sample.workingset_refault_pages,
                    sample.file_cache_pages,
                )
        self._after_kill_cycle = killed
        self._apply_limit_decay()

        return LmkdReclaimDecision(
            level=self.level,
            level_name=LEVEL_NAMES[self.level],
            kill_allowed=kill_allowed,
            reason=reason,
            victim=victim,
            min_adj=min_adj,
            psi_some_stall_ms=round(some_ms, 3),
            psi_full_stall_ms=round(full_ms, 3),
            thrashing_pct=self.thrashing_pct,
            thrashing_limit=limit_used,
            thrashing=self.thrashing,
            swap_free_pct=self.swap_free_pct,
            swap_low=self.swap_low,
            cooldown_remaining_ms=cooldown,
            swappable_kb=self.swappable_kb,
            direct_reclaim_stuck=direct_stuck,
            lowmem=lowmem,
            pressure_after_kill=after_kill_guard,
            thrashing_source=self.thrashing_source,
        )
