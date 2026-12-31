"""换出代价模型：把 zram 换出的代价（压缩 CPU 耗时 + 推高 PSI some）推广到全部换出。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md` 第 7.9、7.10 节。

第 7.9 节把「换出不是免费的」只挂在 PSI 反压换出上（`PsiBackpressureConfig` 的
`swap_cost_some_per_mb / compress_ms_per_mb`）；但真实内核里常规水位回收（kswapd / direct
reclaim 的 `_swap_out`）与反压提前回收走的是**同一条 zram 压缩路径**。本模块把代价系数提升为
独立的换出代价模型，供 `SimConfig.swap_cost` 使用：

- `SwapCostConfig`：两个线性系数 + 作用范围 `scope`：
  - `scope="all"`（默认）：常规水位换出 + 反压换出**全部**计代价；
  - `scope="backpressure"`：只对反压换出计代价（等价于第 7.9 节的旧系数口径，用于对照/回归）；
- `SwapCostModel`：
  - `charged_kb(regular_swapped_kb, backpressure_swapped_kb)`：按 scope 算出本步计入代价的换出量；
  - `swap_cost_some(swapped_kb)`：`round(swapped_kb × 系数 / 1024, 3)`（≤0 或系数 0 → 0.0），
    由 `reclaim_sim` 经 `PsiDynamics.add_some` 叠加到 some avg10；
  - `compress_ms(swapped_kb)`：同口径折算 zram 压缩 CPU 耗时（ms）。

两个系数默认 0.0（不计代价）；数值校验用 `not (x >= 0.0)` 同时拦住负数与 NaN。
所有数值都是教学取值，不是任何真机标定结果。
"""
from __future__ import annotations

from dataclasses import dataclass

# scope 取值
SCOPE_ALL = "all"  # 常规水位换出 + 反压换出都计代价
SCOPE_BACKPRESSURE = "backpressure"  # 仅反压换出计代价（等价旧 PsiBackpressureConfig 系数）
SCOPES = (SCOPE_ALL, SCOPE_BACKPRESSURE)


@dataclass(frozen=True)
class SwapCostConfig:
    """换出代价配置（线性系数，教学默认值 0.0 = 不计代价）。

    - swap_cost_some_per_mb：每换出 1 MB（1024 kB）原始匿名页，额外把 some avg10 推高多少个百分点；
    - compress_ms_per_mb：每换出 1 MB 原始匿名页的 zram 压缩 CPU 耗时（毫秒）；
    - scope：代价作用范围，`"all"`（默认，全部换出）或 `"backpressure"`（仅反压换出）。
    """

    swap_cost_some_per_mb: float = 0.0
    compress_ms_per_mb: float = 0.0
    scope: str = SCOPE_ALL


def validate_swap_cost_config(config: SwapCostConfig) -> None:
    """校验换出代价配置：scope 合法、两系数非负且非 NaN（失败抛 ValueError）。"""
    if config.scope not in SCOPES:
        raise ValueError("scope 必须是 'all' 或 'backpressure' 之一")
    # 用 `not (x >= 0.0)` 同时拦住负数与 NaN
    if not (config.swap_cost_some_per_mb >= 0.0):
        raise ValueError("swap_cost_some_per_mb 不能为负")
    if not (config.compress_ms_per_mb >= 0.0):
        raise ValueError("compress_ms_per_mb 不能为负")


class SwapCostModel:
    """换出代价折算器（无状态）：按 scope 决定计入代价的换出量，再线性折算 some 增量与压缩耗时。"""

    def __init__(self, config: SwapCostConfig | None = None) -> None:
        self.config = config or SwapCostConfig()
        validate_swap_cost_config(self.config)

    @property
    def scope(self) -> str:
        return self.config.scope

    def charges_regular_swaps(self) -> bool:
        """常规水位回收（kswapd / direct 的 `_swap_out`）是否计代价。"""
        return self.config.scope == SCOPE_ALL

    def charged_kb(self, regular_swapped_kb: int, backpressure_swapped_kb: int) -> int:
        """本步计入代价的换出量（kB）。

        - `scope="all"`：常规换出 + 反压换出；
        - `scope="backpressure"`：只算反压换出（常规换出不计）；
        - 负数按 0 处理，返回非负整数。
        """
        regular = max(0, regular_swapped_kb) if self.charges_regular_swaps() else 0
        backpressure = max(0, backpressure_swapped_kb)
        return regular + backpressure

    def swap_cost_some(self, swapped_kb: int) -> float:
        """换出 `swapped_kb` kB 原始匿名页带来的 some avg10 额外增量（百分点）。

        `swapped_kb <= 0` 或系数为 0 时返回 0.0；否则 `round(swapped_kb * 系数 / 1024, 3)`。
        """
        if swapped_kb <= 0 or self.config.swap_cost_some_per_mb <= 0.0:
            return 0.0
        return round(swapped_kb * self.config.swap_cost_some_per_mb / 1024.0, 3)

    def compress_ms(self, swapped_kb: int) -> float:
        """换出 `swapped_kb` kB 原始匿名页的 zram 压缩 CPU 耗时（ms）。

        `swapped_kb <= 0` 或系数为 0 时返回 0.0；否则 `round(swapped_kb * 系数 / 1024, 3)`。
        """
        if swapped_kb <= 0 or self.config.compress_ms_per_mb <= 0.0:
            return 0.0
        return round(swapped_kb * self.config.compress_ms_per_mb / 1024.0, 3)
