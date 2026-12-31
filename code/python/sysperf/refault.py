"""workingset refault（文件页工作集回读）与 lmkd 窗口抖动（thrashing）判定的教学模型。

对应知识点：`knowledge/02-lmkd-psi.md` 第 4.6 节、`knowledge/12-end-to-end-reclaim-simulation.md` 第 7.6 节。

背景：文件页（file-backed page cache）被回收后再次缺页回读时，若该页的 workingset 影子项仍
标记它属于活跃工作集，内核 `/proc/vmstat` 的 `workingset_refault_file` 计数就 +1（单位是页）。
Android lmkd（`lmkd.cpp` `mp_event_psi` 的更新段）把它和 file-backed pagecache 大小比较：

    thrashing = (workingset_refault_file - init_ws_refault) * 100 / (base_file_lru + 1)
    thrashing += prev_thrash_growth

- `base_file_lru` 是窗口起点采到的 `nr_inactive_file + nr_active_file`（页）；
- 跨过 `THRASHING_RESET_INTERVAL_MS` 窗口时，先把上一窗口增量折算成增长率 `prev_thrash_growth`：
  若跨过多个窗口（`windows_passed > 1`）**或**增长率低于当前 `thrashing_limit`，就右移
  `windows_passed` 位衰减；然后把基线重设到当前 refault 计数与当前 file cache 页数；
- 击杀进程后 lmkd 会重设窗口基线并把 `prev_thrash_growth` 清零（本模块 `reset_after_kill()`）。

本模块只复刻这个窗口 / 衰减 / 重置口径，不读取真实 vmstat；整数运算与 `lmkd.cpp` 一致
（向下取整、`>> windows_passed`）。`RefaultConfig` 的默认值都是教学取值，不是真机标定值：
`window_ms` 对应 lmkd 的 `THRASHING_RESET_INTERVAL_MS`（不同 Android 版本取值不同，本模型取 60000 ms）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class RefaultConfig:
    """workingset refault 抖动统计配置。

    - page_kb：内核页大小（kB，默认 4），用于把 kB 折算成 refault 页数；
    - window_ms：thrashing 统计窗口长度（毫秒，对应 lmkd.cpp 的 THRASHING_RESET_INTERVAL_MS，
      教学默认 60000 ms）。
    """

    page_kb: int = 4
    window_ms: int = 60_000


def validate_refault_config(config: RefaultConfig) -> None:
    if config.page_kb <= 0:
        raise ValueError("page_kb 必须 > 0")
    if config.window_ms <= 0:
        raise ValueError("window_ms 必须 > 0")


def kb_to_pages(kb: int, page_kb: int = 4) -> int:
    """把 kB 折算成内核页数（向上取整；0 → 0）。"""
    if kb < 0:
        raise ValueError("kb 不能为负")
    if page_kb <= 0:
        raise ValueError("page_kb 必须 > 0")
    if kb == 0:
        return 0
    return math.ceil(kb / page_kb)


class WorkingsetThrashTracker:
    """把累计 `workingset_refault` 页数与 file cache 页数按 lmkd 窗口口径折成 thrashing 百分比。"""

    def __init__(self, config: RefaultConfig | None = None) -> None:
        self.config = config or RefaultConfig()
        validate_refault_config(self.config)
        self.window_start_ms: int | None = None
        self.base_file_pages: int = 0
        self.init_refault_pages: int = 0
        self.prev_thrash_growth: int = 0
        self.thrashing: int = 0
        self.max_thrashing: int = 0
        self.windows: int = 0

    def observe(
        self,
        now_ms: int,
        refault_pages: int,
        file_cache_pages: int,
        thrashing_limit: float = 100.0,
    ) -> int:
        """推进一轮统计，返回本轮 thrashing 百分比（整数，向下取整）。

        - 第一次调用建立窗口基线（`thrashing` 记 0）；
        - `now_ms - window_start_ms > window_ms` 视为跨窗：结算上一窗口并重设基线；
        - 否则用累计增量 `(refault_pages - init_refault_pages) * 100 // (base_file_pages + 1)`
          再加上上一窗口的（已衰减）增长率 `prev_thrash_growth`；
        - `refault_pages` 小于窗口基线（计数器回绕 / 样本非单调）时按无增量处理；
        - `now_ms` 早于上一次统计时间、或入参为负 → `ValueError`。
        """
        if refault_pages < 0 or file_cache_pages < 0:
            raise ValueError("refault_pages / file_cache_pages 不能为负")
        if self.window_start_ms is not None and now_ms < self.window_start_ms:
            raise ValueError("now_ms 不能早于上一次统计的时间（window_start_ms）")
        refault_pages = max(refault_pages, self.init_refault_pages)
        if self.window_start_ms is None:
            self.window_start_ms = now_ms
            self.base_file_pages = max(0, file_cache_pages)
            self.init_refault_pages = refault_pages
            self.thrashing = 0
            return 0
        since = now_ms - self.window_start_ms
        if since > self.config.window_ms:
            growth = (refault_pages - self.init_refault_pages) * 100 // (
                self.base_file_pages + 1
            )
            windows_passed = since // self.config.window_ms
            if windows_passed > 1 or growth < thrashing_limit:
                growth >>= windows_passed
            self.prev_thrash_growth = growth
            self.base_file_pages = max(0, file_cache_pages)
            self.init_refault_pages = refault_pages
            self.window_start_ms = now_ms
            self.windows += 1
            self.thrashing = growth
        else:
            growth = (refault_pages - self.init_refault_pages) * 100 // (
                self.base_file_pages + 1
            )
            self.thrashing = growth + self.prev_thrash_growth
        if self.thrashing > self.max_thrashing:
            self.max_thrashing = self.thrashing
        return self.thrashing

    def reset_after_kill(
        self, now_ms: int, refault_pages: int, file_cache_pages: int
    ) -> None:
        """lmkd 在击杀进程后重设窗口基线并把 `prev_thrash_growth` 清零（`max_thrashing` 保留）。"""
        if refault_pages < 0 or file_cache_pages < 0:
            raise ValueError("refault_pages / file_cache_pages 不能为负")
        self.window_start_ms = now_ms
        self.base_file_pages = max(0, file_cache_pages)
        self.init_refault_pages = refault_pages
        self.prev_thrash_growth = 0
        self.thrashing = 0
