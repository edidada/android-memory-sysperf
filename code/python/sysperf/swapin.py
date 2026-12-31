"""zram swap-in（换入缺页）建模：解压耗时 + some 反馈 + swap 账本回退。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md` 第 7.13 节。

背景：第 7.4~7.12 节只建模了「换出」（文件页回收 → zram 压缩换出，压缩耗时与 some 代价可选计入），
换出的匿名页被再次访问时的 **swap-in fault**（`/proc/vmstat` 的 `pswpin`，单位页）一直是差距项：
- cached / frozen 进程的匿名页换出到 zram 后，进程再次被访问时内核要把压缩块解压回物理页
  （zram `zcomp` 解压，CPU 耗时；解压与压缩共享同一批 CPU，是「压缩/解压耗时 → some 抬升 → 反压提前
  换出 → 更多页被换出 → 需要时再换入」这条反馈环的另一半）；
- 解压后压缩块从 zram 释放（`zram_used_kb` 下降、swap 占用回退），但原始匿名页重新占用物理内存：
  空闲净减少 `x − int(x / ratio)`——与换出时净释放的量对称；
- 如果空闲本来就在 low 附近，这次「换入」立刻把空闲打回 low 以下 → 本步就会触发 kswapd /
  direct reclaim 把同样的页再换出去一遍——「换入-换出抖动」（`reclaim_sim.step()` 把换入放在
  alloc 之后、水位判定之前，抖动自然出现）。

本模块只提供配置与无状态折算：
- `SwapInConfig`：`page_kb`（换算页数的内核页大小，默认 4）、`fault_kb_per_step`
  （每步最多换入的原始匿名页 kB，0 = 不换入）、`decompress_ms_per_mb`（zram 解压每 MB 原始匿名页的
  CPU 耗时，毫秒）、`cost_some_per_mb`（每换入 1 MB 原始匿名页额外把 some avg10 推高多少个百分点，
  经 `PsiDynamics.add_some` 叠加）；
- `SwapInModel`：`decompress_ms(x)` / `swap_in_some(x)` 都按 `round(x × 系数 / 1024, 3)` 折算，
  `x <= 0` 或系数 0 时返回 0.0。

所有默认值都是教学取值（0.0 = 不计代价），不是真机标定。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SwapInConfig:
    """zram 换入缺页配置（线性系数，教学默认值 0.0 = 不计代价）。

    - page_kb：内核页大小（kB，默认 4），用于把换入 kB 折算成 `pswpin` 页数；
    - fault_kb_per_step：每步 alloc 之后最多从 zram 换入多少原始匿名页 kB（0 = 不换入）；
    - decompress_ms_per_mb：每换入 1 MB（1024 kB）原始匿名页的 zram 解压 CPU 耗时（毫秒）；
    - cost_some_per_mb：每换入 1 MB 原始匿名页额外把 some avg10 推高多少个百分点（需要同时启用 `psi`）。
    """

    page_kb: int = 4
    fault_kb_per_step: int = 0
    decompress_ms_per_mb: float = 0.0
    cost_some_per_mb: float = 0.0


def validate_swap_in_config(config: SwapInConfig) -> None:
    """校验换入配置：page_kb > 0、fault_kb_per_step 非负、两系数非负且非 NaN（失败抛 ValueError）。"""
    if config.page_kb <= 0:
        raise ValueError("page_kb 必须 > 0")
    if config.fault_kb_per_step < 0:
        raise ValueError("fault_kb_per_step 不能为负")
    # 用 `not (x >= 0.0)` 同时拦住负数与 NaN
    if not (config.decompress_ms_per_mb >= 0.0):
        raise ValueError("decompress_ms_per_mb 不能为负")
    if not (config.cost_some_per_mb >= 0.0):
        raise ValueError("cost_some_per_mb 不能为负")


class SwapInModel:
    """换入代价折算器（无状态）：把换入 zram 的原始匿名页 kB 折成解压耗时与 some 增量。"""

    def __init__(self, config: SwapInConfig | None = None) -> None:
        self.config = config or SwapInConfig()
        validate_swap_in_config(self.config)

    def decompress_ms(self, swapped_in_kb: int) -> float:
        """换入 `swapped_in_kb` kB 原始匿名页的 zram 解压 CPU 耗时（ms）。

        `swapped_in_kb <= 0` 或系数为 0 时返回 0.0；否则 `round(kb × 系数 / 1024, 3)`。
        """
        if swapped_in_kb <= 0 or self.config.decompress_ms_per_mb <= 0.0:
            return 0.0
        return round(
            swapped_in_kb * self.config.decompress_ms_per_mb / 1024.0, 3
        )

    def swap_in_some(self, swapped_in_kb: int) -> float:
        """换入 `swapped_in_kb` kB 原始匿名页带来的 some avg10 额外增量（百分点）。

        `swapped_in_kb <= 0` 或系数为 0 时返回 0.0；否则 `round(kb × 系数 / 1024, 3)`。
        """
        if swapped_in_kb <= 0 or self.config.cost_some_per_mb <= 0.0:
            return 0.0
        return round(swapped_in_kb * self.config.cost_some_per_mb / 1024.0, 3)
