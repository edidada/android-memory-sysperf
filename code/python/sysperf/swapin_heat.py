"""按访问热度的换入率（事件驱动换入）模型：knowledge/12 7.17 节。

7.13 节的 `SimConfig.swap_in` 把 zram swap-in 缺页建成了「每步固定预算 `fault_kb_per_step`、
候选按 `(-oom_score_adj, pid)` 取」——它回答的是「每步最多换回多少」，不是「谁会被换回」。
真实内核里 swap-in fault 是**事件驱动**的：进程访问了已换出到 zram 的匿名页 → 缺页 →
从 zram 解压换回；被频繁访问的进程（热）换入率高，长期不访问的进程（冷）几乎不换入。
本模块把「访问热度 → 换入率」这一步抽出来，供 `reclaim_sim.MemorySimulator` 的
`SimConfig.swap_in_heat` 使用：

- `SwapInHeatConfig`：`decay`（每步热度保留系数，`0 < decay <= 1`，默认 0.5）与
  `fault_rate`（满热进程每步最多换回其 zram 原始匿名页的比例，`0 < fault_rate <= 1`，默认 0.5）；
- `access_density(accessed_kb, swapped_kb)`：本步访问密度 `min(1.0, accessed_kb / swapped_kb)`，
  `accessed_kb <= 0` 或 `swapped_kb <= 0` 时为 0.0（「访问量超过已换出页」按 1.0 封顶）；
- `SwapInHeatModel.next_heat(prev_heat, accessed_kb, swapped_kb)`：漏桶式热度
  `heat = min(1.0, round(decay × prev_heat + density, 6))`——有访问就加密度、无访问按 `decay` 衰减，
  封顶 1.0；首次全量访问（density = 1.0）一步到满热；
- `SwapInHeatModel.fault_kb(heat, accessed_kb, orig_backed_kb)`：本步换入量
  `min(orig_backed_kb, accessed_kb, floor(orig_backed_kb × fault_rate × heat + 1e-9))`——
  「本步访问了多少」是需求上限、「`fault_rate × heat`」是换入率上限、「zram 里还在的页」是供给上限。

所有默认值都是教学取值，不是真机标定（真实内核的 workingset / LRU 活跃度、fault-around、
readahead 与 swap slot 映射都没有复刻）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

# 热度四舍五入位数（与 PsiDynamics 的 3 位小数口径区分：density 可能是 1/3 这类无限小数）
HEAT_DECIMALS = 6


@dataclass(frozen=True)
class SwapInHeatConfig:
    """按访问热度的换入率配置（教学默认值）。

    - decay：每步热度的保留系数，`0 < decay <= 1`（0.5 = 无访问时每步热度减半）；
    - fault_rate：满热（heat = 1.0）进程每步最多换回其 zram 原始匿名页的比例，
      `0 < fault_rate <= 1`（0.5 = 满热时每步最多换回一半）。
    """

    decay: float = 0.5
    fault_rate: float = 0.5


def validate_swap_in_heat_config(config: SwapInHeatConfig) -> None:
    """校验热度配置：decay ∈ (0, 1]、fault_rate ∈ (0, 1]（`not (x > 0)` 同时拦住 0、负数与 NaN）。"""
    if not (config.decay > 0.0 and config.decay <= 1.0):
        raise ValueError("decay 必须在 (0, 1] 内")
    if not (config.fault_rate > 0.0 and config.fault_rate <= 1.0):
        raise ValueError("fault_rate 必须在 (0, 1] 内")


def access_density(accessed_kb: int, swapped_kb: int) -> float:
    """本步访问密度：`min(1.0, accessed_kb / swapped_kb)`；无访问或无已换出页时为 0.0。"""
    if accessed_kb <= 0 or swapped_kb <= 0:
        return 0.0
    return min(1.0, accessed_kb / swapped_kb)


class SwapInHeatModel:
    """访问热度 → 换入率折算器（无状态，热度本身由调用方按进程保存）。"""

    def __init__(self, config: SwapInHeatConfig | None = None) -> None:
        self.config = config or SwapInHeatConfig()
        validate_swap_in_heat_config(self.config)

    def next_heat(self, prev_heat: float, accessed_kb: int, swapped_kb: int) -> float:
        """推进一个进程一步的热度：`min(1.0, round(decay × prev_heat + density, 6))`。

        `prev_heat` 负数按 0.0 处理；`accessed_kb <= 0` 时只做衰减（密度 0.0）。
        """
        prev = max(0.0, prev_heat)
        density = access_density(accessed_kb, swapped_kb)
        return min(1.0, round(self.config.decay * prev + density, HEAT_DECIMALS))

    def rate(self, heat: float) -> float:
        """本步换入率 `fault_rate × heat`（heat 钳制到 [0, 1]）。"""
        clamped = min(1.0, max(0.0, heat))
        return round(self.config.fault_rate * clamped, HEAT_DECIMALS)

    def fault_kb(self, heat: float, accessed_kb: int, orig_backed_kb: int) -> int:
        """本步换入原始匿名页 kB：`min(orig_backed_kb, accessed_kb, floor(orig_backed × fault_rate × heat))`。

        任一输入 `<= 0` 时返回 0；`floor(... + 1e-9)` 只用于抵消浮点乘法误差（如 0.5 × 0.5 的表示误差），
        不是四舍五入。
        """
        if accessed_kb <= 0 or orig_backed_kb <= 0:
            return 0
        clamped = min(1.0, max(0.0, heat))
        cap = math.floor(orig_backed_kb * self.config.fault_rate * clamped + 1e-9)
        return max(0, min(orig_backed_kb, accessed_kb, cap))
