"""LMKD 压力等级判定与 victim 选择的教学模型。

注意：这是把 lmkd.cpp 的决策思路简化成可单元测试的规则，
不是源码复刻；真实 lmkd 还要结合 PSI monitor 事件、swap 余量、thrashing、
kill_timeout 冷却等（见 knowledge/02-lmkd-psi.md）。
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

NONE, LOW, MEDIUM, CRITICAL = 0, 1, 2, 3
LEVEL_NAMES = {NONE: "none", LOW: "low", MEDIUM: "medium", CRITICAL: "critical"}


def decide_kill_level(
    mem_available_kb: int,
    mem_total_kb: int,
    psi_some_avg10: float = 0.0,
    *,
    low_ratio: float = 0.10,
    medium_ratio: float = 0.05,
    critical_ratio: float = 0.02,
    psi_low: float = 10.0,
    psi_medium: float = 40.0,
    psi_critical: float = 70.0,
) -> int:
    """综合空闲内存比例与 PSI some avg10，返回压力等级（NONE/LOW/MEDIUM/CRITICAL）。

    规则（二者取较高等级）：
    - 可用比例 <= critical_ratio 或 psi >= psi_critical -> CRITICAL
    - 可用比例 <= medium_ratio   或 psi >= psi_medium   -> MEDIUM
    - 可用比例 <= low_ratio      或 psi >= psi_low      -> LOW
    """
    if mem_total_kb <= 0:
        raise ValueError("mem_total_kb 必须 > 0")

    level = NONE
    ratio = mem_available_kb / mem_total_kb
    if ratio <= critical_ratio:
        level = CRITICAL
    elif ratio <= medium_ratio:
        level = MEDIUM
    elif ratio <= low_ratio:
        level = LOW

    if psi_some_avg10 >= psi_critical:
        level = max(level, CRITICAL)
    elif psi_some_avg10 >= psi_medium:
        level = max(level, MEDIUM)
    elif psi_some_avg10 >= psi_low:
        level = max(level, LOW)

    return level


def select_victim(
    processes: List[Dict], *, kill_heaviest: bool = True
) -> Optional[Dict]:
    """从进程列表中选一个被杀进程。

    processes 元素至少包含 "oom_score_adj"，可选 "rss_kb"、"pid"、"name"。
    - 过滤掉 oom_score_adj < 0 的进程（系统关键进程，视为不可杀）；
    - 优先选 oom_score_adj 最大的；
    - kill_heaviest=True 时同分选 rss_kb 最大的；否则同分选 pid 最小的（确定性）。
    """
    candidates = [p for p in processes if p.get("oom_score_adj", 0) >= 0]
    if not candidates:
        return None
    if kill_heaviest:
        return max(
            candidates,
            key=lambda p: (p["oom_score_adj"], p.get("rss_kb", 0), p.get("pid", 0)),
        )
    return max(candidates, key=lambda p: (p["oom_score_adj"], -p.get("pid", 0)))


def simulate_reclaim(
    processes: List[Dict],
    free_kb: int,
    target_free_kb: int,
    *,
    kill_heaviest: bool = True,
) -> Tuple[List[Dict], int]:
    """模拟：反复选 victim 杀掉，直到空闲内存 >= target 或没有可杀进程。

    返回 (被杀的进程列表, 最终空闲内存 kB)。被杀进程的 rss_kb 累加到空闲内存。
    """
    alive = [dict(p) for p in processes]
    killed: List[Dict] = []
    while free_kb < target_free_kb:
        victim = select_victim(alive, kill_heaviest=kill_heaviest)
        if victim is None:
            break
        alive.remove(victim)
        killed.append(victim)
        free_kb += int(victim.get("rss_kb", 0))
    return killed, free_kb
