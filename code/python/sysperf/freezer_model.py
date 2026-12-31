"""缓存进程 -> 冻结（App Freezer）的简化状态机模型。"""
from __future__ import annotations

from dataclasses import dataclass

ACTIVE = "active"
CACHED = "cached"
FROZEN = "frozen"

VALID_STATES = (ACTIVE, CACHED, FROZEN)


@dataclass
class FreezeConfig:
    """防抖时间：进入缓存后等待多久才允许冻结（对应系统 freeze_debounce_timeout）。"""

    debounce_ms: int = 10_000
    freeze_enabled: bool = True


class CachedProcessFSM:
    """单个应用进程的简化生命周期：

    active --on_background--> cached --(超过 debounce 且开启冻结)--> frozen
    active/cached/frozen --on_foreground--> active

    说明：冻结进程的内存仍在，LMKD 仍然可以杀它（is_killable 对 cached/frozen 都为 True）。
    """

    def __init__(self, name: str, config: FreezeConfig | None = None) -> None:
        self.name = name
        self.config = config or FreezeConfig()
        self.state = ACTIVE
        self._background_since_ms: int | None = None

    def on_background(self, now_ms: int) -> None:
        self.state = CACHED
        self._background_since_ms = now_ms

    def on_foreground(self, now_ms: int) -> None:
        self.state = ACTIVE
        self._background_since_ms = None

    def tick(self, now_ms: int) -> None:
        """推进时间：缓存进程经过防抖时间后进入冻结状态。"""
        if self.state != CACHED or self._background_since_ms is None:
            return
        if not self.config.freeze_enabled:
            return
        if now_ms - self._background_since_ms >= self.config.debounce_ms:
            self.state = FROZEN

    def is_frozen(self) -> bool:
        return self.state == FROZEN

    def is_killable_by_lmkd(self) -> bool:
        """缓存/冻结进程都可以被 LMKD 回收；活跃进程不参与。"""
        return self.state in (CACHED, FROZEN)
