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

模型假设（与现实的差距见 knowledge/12 第 7 节）：
- 只模拟"内存分配导致空闲下降"这一条主线，不模拟释放、kswapd 异步延迟、swap 回读 refault；
- 空闲内存钳制在 0：分配超过当前空闲时记 free=0，缺口靠随后的回收/kill 补（杀不掉时用
  blocked_reason 标记，真实系统此时是持续 direct reclaim 甚至内核 OOM）；
- 文件页回收只针对 cached/frozen，不区分 page cache / 匿名页 LRU 细节；
- 杀进程只看水位（低于 min 且回收无果），真实 LMKD 主要由 PSI（some/full stall）触发；
- 所有默认值（水位、zram 上限、压缩比、冷却时间）都是教学默认值，不是任何真机标定值。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

from .freezer_model import CACHED, FROZEN
from .lmkd import select_victim
from .watermark import DIRECT_RECLAIM, KSWAPD, OK, reclaim_action

# 本模型里可被回收（文件页 / 换出匿名页 / 被杀）的进程状态
RECLAIMABLE_STATES = (CACHED, FROZEN)


@dataclass(frozen=True)
class SimConfig:
    """仿真配置（教学默认值：8 GB 总内存、low 300 MB / min 200 MB 水位）。

    - mem_total_kb：物理内存总量；
    - low_watermark_kb / min_watermark_kb：与 `watermark.py` 同口径的空闲水位；
    - zram_limit_kb：zram 压缩后可占用的物理内存上限；
    - compress_ratio：压缩比 = 原始匿名页 kB / 压缩后 kB，必须 > 1；
    - kill_timeout_ms：两次 kill 的最小间隔（LMKD 防连杀冷却）；
    - reclaim_adj_threshold：`oom_score_adj >=` 该值才算缓存类进程、才可被杀；
    - kill_heaviest：同 adj 时是否优先杀 rss 最大的（透传给 `lmkd.select_victim`）。
    """

    mem_total_kb: int = 8 * 1024 * 1024
    low_watermark_kb: int = 300_000
    min_watermark_kb: int = 200_000
    zram_limit_kb: int = 2 * 1024 * 1024
    compress_ratio: float = 2.0
    kill_timeout_ms: int = 1_000
    reclaim_adj_threshold: int = 900
    kill_heaviest: bool = True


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
    swapped_kb: int = 0  # 累计换出到 zram 的原始匿名页 kB
    zram_kb: int = 0     # 当前在 zram 中占用的压缩后 kB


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
        self.processes: list[SimProcess] = list(processes)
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
        self.history: list[StepResult] = []

    # ---------- 查询 ----------
    @property
    def watermarks(self) -> dict[str, int]:
        return {"min": self.config.min_watermark_kb, "low": self.config.low_watermark_kb}

    def alive_processes(self) -> list[SimProcess]:
        return [p for p in self.processes if not p.killed]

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
            self.free_kb += take
            reclaimed += take
            need -= take
        return reclaimed

    def _swap_out(self, target_kb: int) -> int:
        """把 cached/frozen 进程的匿名页换出到 zram，返回换出的原始匿名页 kB 总量。"""
        ratio = self.config.compress_ratio
        swapped = 0
        candidates = [
            p
            for p in self.processes
            if not p.killed and p.state in RECLAIMABLE_STATES and p.anon_kb > 0
        ]
        candidates.sort(key=lambda p: (-p.oom_score_adj, p.pid))
        for p in candidates:
            need = target_kb - self.free_kb
            if need <= 0:
                break
            zram_free_kb = self.config.zram_limit_kb - self.zram_used_kb
            if zram_free_kb <= 0:
                break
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
        return swapped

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
        victim.killed = True
        self.last_kill_ts_ms = ts_ms
        self.kill_count += 1
        return freed

    # ---------- 主流程 ----------
    def step(self, alloc_kb: int, ts_ms: int) -> StepResult:
        """分配 alloc_kb 内存并推进一次回收；返回本次结果并记入 history。"""
        if alloc_kb < 0:
            raise ValueError("alloc_kb 不能为负")
        cfg = self.config
        # 空闲不会为负：触底为 0 表示继续分配只能靠"回收出内存"来满足（真实系统此时是持续
        # direct reclaim / 触发内核 OOM，模型用 blocked_reason 标记）
        self.free_kb = max(0, self.free_kb - alloc_kb)
        action = reclaim_action(self.free_kb, self.watermarks)

        reclaimed_file_kb = 0
        swapped_kb = 0
        if action != OK:
            # 无论 kswapd 还是 direct reclaim，都把空闲拉回到 low 水位
            reclaimed_file_kb = self._reclaim_file(cfg.low_watermark_kb)
            swapped_kb = self._swap_out(cfg.low_watermark_kb)

        kills: list[KillEvent] = []
        blocked_reason: str | None = None
        while self.free_kb < cfg.min_watermark_kb:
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
                    reason="direct_reclaim",
                )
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
        )
        self.history.append(result)
        return result

    def run(self, steps: Iterable[tuple[int, int]]) -> dict:
        """按 (ts_ms, alloc_kb) 顺序回放一串分配，返回 `summary()` 聚合结果。"""
        for ts_ms, alloc_kb in steps:
            self.step(alloc_kb, ts_ms)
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
        }
